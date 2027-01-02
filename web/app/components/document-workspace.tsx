'use client';

import { FormEvent, Suspense, use, useCallback, useEffect, useMemo, useRef, useState, type ComponentProps } from 'react';
import {
  collectSessionOfficialTerms,
  scanConsistencyLqa,
  type ConsistencyScanResult,
  type OfficialTermIndex,
} from '../../lib/consistency-lqa';
import { hasTargetContent as draftHasTargetContent, projection, summary } from '../../lib/draft-ownership';
import { createAutoScan, prepareEditorKernel, retainSharedTextKernelClient, warmupTextKernel } from '../../lib/structure-worker-client';
import { liveReferences, selectionReferences } from '../../lib/tm-segment';
import type { TermbaseEntry } from '../../lib/termbase';
import { findingVerdictCounts } from '../../lib/review-navigation.js';
import { scalarToUtf16 } from '../../lib/review-report.js';
import { msg } from '../../lib/messages';
import { downloadFile } from '../../lib/download-file';
import { scalarLength } from '../../lib/text-offsets.js';
import { isLong, openTermPlaces, sessionReviewFeatures, termSegments } from '../../lib/long-review';
import { judgedReport, structureSummary, structureViews } from '../../lib/structure-layer';
import {
  CAPABILITY_KNOWLEDGE_RETRIEVAL,
  CAPABILITY_PROMPT_REFERENCES,
} from '../../lib/knowledge-query.js';
import { CAPABILITY_KNOWLEDGE_INSPECT } from '../../lib/knowledge-inspect.js';
import { extractWordAtCaret } from '../../lib/content-intent';
import { filterExactLocalizedMatches } from '../../lib/localized-terms.js';
import {
  CAPABILITY_LOCALIZED_TERMS,
  CAPABILITY_LOCALIZED_TERMS_CANDIDATES,
} from '../../lib/semantic-review.js';
import { CAPABILITY_DOCUMENT_TRANSLATION } from '../../lib/document-wire.js';
import { useRuntime, useRuntimeStore } from '../../lib/runtime-provider';
import { isSelfHosted } from '../../lib/ui-runtime';
import { resolveTmAutoReuseBasisFromRuntime, tmDisplayMatchBasis } from '../../lib/tm-live-provenance';
import { semanticMsg } from '../../lib/semantic-messages';
import type { ManualAttentionDetail } from './semantic-workbench';
import {
  createWorkbenchController,
  currentSubtitleQaView,
  reviewSelection,
  type WorkbenchController,
  type WorkbenchSnapshot,
} from '../../lib/workbench-controller';
import { defaultSrtQaPreset } from '../../lib/structured-formats';
import { shallowEqual, useSettledSlice, useWorkbenchSelector } from '../../lib/use-workbench-selector';
import { hasNonTypingReviewChange, selectWorkspaceCore } from '../../lib/workbench-selector';
import { captureSegmentRowSnapshotStamp, isSegmentRowSnapshotCurrent, type SegmentRowSnapshotStamp } from '../../lib/workbench-segment-filter';
import { scalarOffset, type Draft, type PairView, type TranslationPart, type PendingStructuredImport, type PendingWorkfile, type ScalarOffset, type Span } from '../../lib/workbench-model';
import {
  INITIAL_CONCORDANCE_PERSISTED,
  type ConcordancePersisted,
  type ConcordanceRequestManager,
  type ConcordanceSeed,
} from './concordance-panel';
import type { EditorEdit, EditorHighlight, EditorHighlightClickInfo, EditorSurfaceHandle } from './editor-surface';
import { INITIAL_KNOWLEDGE_PERSISTED, type KnowledgeLookupPersisted, type KnowledgeLookupRequestManager } from './knowledge-lookup';
import { INITIAL_MY_TERMS_PERSISTED, type MyTermsPersisted } from './my-terms';
import type { QuickTermLookupPersisted, QuickTermLookupRequestManager } from './quick-term-lookup';
import { RuntimeStatus } from './runtime-status';
import { useUiLanguage } from './ui-language-context';
import { useCanonicalAndLeaveGuard } from './workspace/use-canonical-guard';
import { useLocalDraft, useLocalDraftView } from './workspace/use-local-draft';
import { useRevisionDialog } from './workspace/use-revision-dialog';
import { useTermbaseWorkspace } from './workspace/use-termbase-workspace';
import { useTmWorkspace } from './workspace/use-tm-workspace';
import { ContextPopover, type ContextInspectTrigger } from './workspace/context-popover';
import { WorkspaceDialogs, type PendingReplacement } from './workspace/workspace-dialogs';
import { WorkspaceEditorPane } from './workspace/workspace-editor-pane';
import { buildWorkspaceHighlights, type WorkspaceHighlights } from './workspace/workspace-highlights';
import { WorkspaceInspector, WorkspaceQuickSide, type ConsistencyScanState, type SharedToolsProps } from './workspace/workspace-inspector';
import { formatWorkspaceStatus } from './workspace/workspace-status';
import type { UiLanguage } from '../../lib/ui-language';

const EMPTY_LAYER1: ReturnType<typeof structureViews> = [];
const EMPTY_CONSISTENCY: ConsistencyScanResult = { issues: [], inconsistencies: [], termbaseDrifts: [], scannedSegments: 0 };
const EMPTY_HIGHLIGHTS: WorkspaceHighlights = { sourceHighlights: [], targetHighlights: [], omittedHighlights: 0 };

function sameHighlightList(
  a: readonly EditorHighlight[] | null,
  b: readonly EditorHighlight[] | null,
): boolean {
  if (a === b) return true;
  if (!a || !b || a.length !== b.length) return false;
  for (let i = 0; i < a.length; i += 1) {
    const x = a[i]!;
    const y = b[i]!;
    if (
      x.start !== y.start
      || x.end !== y.end
      || x.kind !== y.kind
      || x.title !== y.title
      || x.expectedText !== y.expectedText
      || x.targetSpan?.start !== y.targetSpan?.start
      || x.targetSpan?.end !== y.targetSpan?.end
    ) {
      return false;
    }
  }
  return true;
}

function sameWorkspaceHighlights(a: WorkspaceHighlights, b: WorkspaceHighlights): boolean {
  return a.omittedHighlights === b.omittedHighlights
    && sameHighlightList(a.sourceHighlights, b.sourceHighlights)
    && sameHighlightList(a.targetHighlights, b.targetHighlights);
}

/**
 * Computes inline editor highlights without subscribing `OpenWorkspace` to every keystroke.
 * CodeMirror locally maps existing marks during continuous typing; recomputation runs immediately
 * on review state transitions and after a 200ms idle settle on large manuscripts.
 */
function useWorkspaceHighlights(
  doc: WorkbenchController,
  options: { quick: boolean; activeSemanticId: string | null; lang: UiLanguage },
) {
  const { quick, activeSemanticId, lang } = options;
  const highlightsDraftRef = useRef<Draft | null>(null);
  const highlights = useSettledSlice<WorkspaceHighlights>(doc, snap => {
    if (quick) return EMPTY_HIGHLIGHTS;
    const { draft, reports, choices, imported, phase, structure, semantic, basis, capabilities } = snap;
    const latest = reports.at(-1) ?? null;
    const hasTermLong = isLong(draft) && semantic.long.records.length > 0;
    const hasStructure = structure.phase === 'done' && Object.keys(structure.results).length > 0;
    if (!latest && !hasTermLong && !hasStructure && semantic.placed.length === 0) return EMPTY_HIGHLIGHTS;
    const sm = semanticMsg(lang);
    const judged = latest ? judgedReport(latest.report) : null;
    const current = latest ? reviewSelection({ draft, choices, reports, imported, phase }).current : false;
    const termRows = hasTermLong ? termSegments(semantic.long, { draft, basis, features: sessionReviewFeatures(capabilities) }) : [];
    const layer1 = hasStructure ? structureViews(draft, structure) : EMPTY_LAYER1;
    return buildWorkspaceHighlights({
      source: draft.source, target: draft.target, current, judged, latest, termRows, layer1,
      placed: semantic.placed, activeSemanticId,
    }, false, draft.source, draft.target, { rules: sm.layers.rules, categories: sm.categories });
  }, {
    active: !quick,
    deps: [quick, activeSemanticId, lang],
    isEqual: sameWorkspaceHighlights,
    immediate: hasNonTypingReviewChange,
    shouldDebounce: (p, n) => n.draft !== p.draft && (
      n.reports.length > 0 || (n.structure.phase === 'done' && Object.keys(n.structure.results).length > 0)
      || n.semantic.placed.length > 0 || n.semantic.long.records.length > 0
    ),
    onCommit: snap => { highlightsDraftRef.current = snap.draft; },
  });
  return { ...(quick ? EMPTY_HIGHLIGHTS : highlights), highlightsDraftRef };
}

/**
 * Computes the integer review badge count without re-rendering `OpenWorkspace` on keystrokes.
 * React bails out when the integer count is unchanged, and large-manuscript keystrokes debounce.
 */
function useReviewBadgeCount(
  doc: WorkbenchController,
  options: {
    quick: boolean;
    consistencyState: ConsistencyScanState;
    scanRetry: number;
    termbaseEntries: readonly TermbaseEntry[];
    lookupMatches: OfficialTermIndex['terms'];
    panelAttention: { manualSplits: number; openPlaces: number };
  },
): number {
  const { quick, consistencyState, scanRetry, termbaseEntries, lookupMatches, panelAttention } = options;
  const count = useSettledSlice(doc, snap => {
    if (quick) return 0;
    const { draft, reports, choices, imported, phase, structure, semantic, basis, capabilities } = snap;
    const latest = reports.at(-1) ?? null;
    const longDoc = isLong(draft);
    const subtitleQaView = currentSubtitleQaView(snap);
    const layer1Summary = Object.keys(structure.results).length ? structureSummary(structureViews(draft, structure)) : { findings: 0, omitted: 0 };
    const scanLive = consistencyState !== null && consistencyState.status === 'ready'
      && isSegmentRowSnapshotCurrent(snap, consistencyState) && consistencyState.scanRetry === scanRetry
      && consistencyState.termbaseEntries === termbaseEntries && consistencyState.lookupMatches === lookupMatches;
    const actionableShort = !longDoc && latest ? findingVerdictCounts(judgedReport(latest.report).report.findings).actionable : 0;
    const pendingChoices = choices.length ? reviewSelection({ draft, choices, reports, imported, phase }).reconciled.filter(item => item.status === 'pending').length : 0;
    const termAttention = longDoc && semantic.long.records.length ? openTermPlaces(termSegments(semantic.long, { draft, basis, features: sessionReviewFeatures(capabilities) })) : 0;
    return (subtitleQaView.status === 'ready' ? subtitleQaView.data.findings.length : 0)
      + layer1Summary.findings + layer1Summary.omitted + (scanLive ? consistencyState.result.issues.length : 0)
      + actionableShort + pendingChoices + panelAttention.manualSplits + panelAttention.openPlaces + termAttention;
  }, {
    active: !quick,
    deps: [quick, consistencyState, scanRetry, termbaseEntries, lookupMatches, panelAttention.manualSplits, panelAttention.openPlaces],
    immediate: hasNonTypingReviewChange,
    shouldDebounce: (p, n) => n.draft !== p.draft && (
      n.choices.length > 0 || Object.keys(n.structure.results).length > 0
      || n.semantic.long.records.length > 0 || n.subtitleQa.phase === 'ready' || consistencyState !== null
    ),
  });
  return quick ? 0 : count;
}

function ContextPopoverBridge({
  doc,
  promptRefsOn,
  ...rest
}: Omit<ComponentProps<typeof ContextPopover>, 'supplied' | 'stale' | 'onApplyTargetSpans'> & {
  doc: WorkbenchController;
  promptRefsOn: boolean;
}) {
  const { trigger, direction } = rest;
  const stale = useWorkbenchSelector(doc, useCallback((s: WorkbenchSnapshot) => s.draft !== trigger.draft, [trigger.draft]));
  const supplied = useMemo(() => {
    if (!promptRefsOn || stale) return null;
    const snap = doc.getSnapshot();
    return selectionReferences(
      trigger.draft, trigger.side, trigger.span, trigger.surface, direction,
      snap.documentPromptReference, snap.segmentPromptReferences,
    );
  }, [doc, promptRefsOn, stale, trigger, direction]);
  const handleApplyTargetSpans = useCallback(
    (spans: readonly Span[], replacement: string) => (doc.getSnapshot().draft === trigger.draft
      ? doc.applyTargetSpansReplacement(spans, replacement) : { appliedCount: 0, firstSpan: null }),
    [doc, trigger.draft],
  );
  return <ContextPopover {...rest} supplied={supplied} stale={stale} onApplyTargetSpans={handleApplyTargetSpans} />;
}

/**
 * The one document workspace. A single controller holds the draft, history, reports and semantic state; quick translation
 * and manuscript review are two layouts of that same document. The editors stay mounted across a mode switch, so moving to
 * manuscript mode (a long text, an imported manuscript, or the user's choice) keeps the texts, history, caret and IME state.
 */
export function DocumentWorkspace() {
  const { lang } = useUiLanguage();
  // Keep the server-rendered inputs live while the editor downloads. React hydrates
  // this boundary only after the first successful load, including a manual retry.
  const [ready] = useState(() => Promise.withResolvers<void>());
  return <>
    <EditorDownload onReady={ready.resolve} />
    <Suspense fallback={<p role="status">{lang === 'zh' ? '正在打开翻译工作台…' : 'Opening the translation workspace…'}</p>}>
      <OpenWorkspace ready={ready.promise} />
    </Suspense>
  </>;
}

function EditorDownload({ onReady }: { onReady: () => void }) {
  const { lang } = useUiLanguage();
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    if (failed) return;
    let active = true;
    prepareEditorKernel().then(onReady, () => { if (active) setFailed(true); });
    return () => { active = false; };
  }, [failed, onReady]);
  if (!failed) return null;
  return <section role="alert">
    <p>{lang === 'zh' ? '编辑器未能载入。保存的草稿仍在原处。' : 'The editor could not load. Your saved drafts are unchanged.'}</p>
    <button type="button" onClick={() => setFailed(false)}>{lang === 'zh' ? '重新打开' : 'Try again'}</button>
  </section>;
}

function OpenWorkspace({ ready: editorReady }: { ready: Promise<void> }) {
  if (typeof window !== 'undefined') use(editorReady);
  const { lang } = useUiLanguage();
  const runtime = useRuntimeStore();
  const { pool, capabilities: runtimeCapabilities } = useRuntime();
  const selfHosted = isSelfHosted();
  const [doc] = useState(() => createWorkbenchController({
    initialLang: lang,
    fetchCapabilities: () => runtime.capabilities(),
    onPoolRefresh: () => runtime.refreshPool(),
    resolveTmAutoReuseBasis: (liveLatest) => resolveTmAutoReuseBasisFromRuntime(runtime, liveLatest),
    getTmServiceBasis: (liveLatest) => {
      const live = runtime.getSnapshot();
      return tmDisplayMatchBasis(live.dictionary, live.meta, liveLatest);
    },
  }));
  const core = useWorkbenchSelector(doc, selectWorkspaceCore, shallowEqual);
  const {
    hasSource, hasTarget, hasSourceContent, hasTargetContent, long: longDocument, holdsWork,
    direction, autoDirection, workspaceMode, resetSignal,
    documentEpoch, phase, translating, notice, contextTrimmed, error,
    sourceLengthForError, runActive: semanticRunActive, latestReport: latest, basisChanged,
    capabilities, importedCanonical, downloadedCanonical,
    structuredFormat, subtitleQaPresetChoice, autoPropagateOnConfirm,
  } = core;
  const quick = workspaceMode === 'quick';

  const [pendingImport, setPendingImport] = useState<PendingReplacement | null>(null);
  const subtitleQaPreset = subtitleQaPresetChoice ?? defaultSrtQaPreset(direction);
  const importDialog = useRef<HTMLDialogElement>(null);
  const keepImportButton = useRef<HTMLButtonElement>(null);
  const [copy, setCopy] = useState<{ targetRevision: number; result: 'done' | 'failed' } | null>(null);
  const copyRevision = copy?.targetRevision ?? null;
  const copyMatches = useWorkbenchSelector(
    doc,
    useCallback((s: WorkbenchSnapshot) => copyRevision !== null && s.targetRevision === copyRevision, [copyRevision]),
  );
  const copied = copyMatches ? copy?.result ?? null : null;
  const [syncScroll, setSyncScroll] = useState(true);
  const [markdownPreview, setMarkdownPreview] = useState(false);
  const [pairingFor, setPairingFor] = useState<number | null>(null);
  const setPairing = useCallback((open: boolean) => {
    if (open) setMarkdownPreview(false);
    setPairingFor(open ? resetSignal : null);
  }, [resetSignal]);
  const reviewPairs = useCallback(() => setPairing(true), [setPairing]);
  const [editorLayout, setEditorLayout] = useState<'split' | 'stacked'>('split');
  const [inspectorTab, setInspectorTab] = useState<'review' | 'terms' | 'memory'>('review');
  const [inspectorOpen, setInspectorOpen] = useState({ epoch: -1, open: false });
  // What only the review panel computes: parts to split by hand and long-document places still to handle.
  const [panelAttention, setPanelAttention] = useState<{ manualSplits: number; openPlaces: number; manualDetail: ManualAttentionDetail }>({ manualSplits: 0, openPlaces: 0, manualDetail: null });
  const reportAttention = useCallback((manualSplits: number, openPlaces: number, manualDetail: ManualAttentionDetail = null) => {
    setPanelAttention(prev => prev.manualSplits === manualSplits && prev.openPlaces === openPlaces && prev.manualDetail === manualDetail
      ? prev : { manualSplits, openPlaces, manualDetail });
  }, []);
  const [askedToCheck, setAskedToCheck] = useState<object | null>(null);
  const showMismatch = useWorkbenchSelector(doc, useCallback((s: WorkbenchSnapshot) => {
    if (quick || panelAttention.manualSplits === 0) return false;
    return doc.holdsFinishedTranslation() || (askedToCheck !== null && summary(s.draft)?.info === askedToCheck);
  }, [doc, quick, panelAttention.manualSplits, askedToCheck]));
  if (inspectorOpen.epoch !== documentEpoch) {
    const snap = doc.getSnapshot();
    setInspectorOpen({
      epoch: documentEpoch,
      open: snap.reports.length > 0 || snap.choices.length > 0 || snap.semantic.results.length > 0 || snap.semantic.long.records.some(record => record?.result),
    });
  }
  const reviewOpen = inspectorOpen.epoch === documentEpoch && inspectorOpen.open;
  // A closed panel counts as the review tab, so what feeds the number on its button stays current.
  const activeTab = reviewOpen ? inspectorTab : 'review';
  const [activeSemanticId, setActiveSemanticId] = useState<string | null>(null);
  const [lookupPersisted, setLookupPersisted] = useState<QuickTermLookupPersisted>({ query: '', terms: { kind: 'idle' }, seeded: false });
  const lookupControllerRef = useRef<AbortController | null>(null);
  const lookupRequestManager = useMemo<QuickTermLookupRequestManager>(() => ({
    set(next) { lookupControllerRef.current?.abort(); lookupControllerRef.current = next; },
    isCurrent(controller) { return lookupControllerRef.current === controller; },
    clearIfCurrent(controller) { if (lookupControllerRef.current === controller) lookupControllerRef.current = null; },
  }), []);
  const [myTermsPersisted, setMyTermsPersisted] = useState<MyTermsPersisted>(INITIAL_MY_TERMS_PERSISTED);
  const [knowledgePersisted, setKnowledgePersisted] = useState<KnowledgeLookupPersisted>(INITIAL_KNOWLEDGE_PERSISTED);
  const knowledgeControllerRef = useRef<AbortController | null>(null);
  const knowledgeRequestManager = useMemo<KnowledgeLookupRequestManager>(() => ({
    set(next) { knowledgeControllerRef.current?.abort(); knowledgeControllerRef.current = next; },
    isCurrent(controller) { return knowledgeControllerRef.current === controller; },
    clearIfCurrent(controller) { if (knowledgeControllerRef.current === controller) knowledgeControllerRef.current = null; },
  }), []);
  const [concordanceOpen, setConcordanceOpen] = useState(false);
  const [concordanceSeed, setConcordanceSeed] = useState<ConcordanceSeed | null>(null);
  const concordanceSeedSeq = useRef(0);
  const [concordancePersisted, setConcordancePersisted] = useState<ConcordancePersisted>(INITIAL_CONCORDANCE_PERSISTED);
  const concordanceControllerRef = useRef<AbortController | null>(null);
  const concordanceRequestManager = useMemo<ConcordanceRequestManager>(() => ({
    set(next) { concordanceControllerRef.current?.abort(); concordanceControllerRef.current = next; },
    isCurrent(controller) { return concordanceControllerRef.current === controller; },
    clearIfCurrent(controller) { if (concordanceControllerRef.current === controller) concordanceControllerRef.current = null; },
  }), []);
  const cursor = useRef<{ side: 'source' | 'target'; offset: ScalarOffset } | null>(null);
  const lastSourceCaretRef = useRef<ScalarOffset | null>(null);
  const lastTargetCaretRef = useRef<ScalarOffset | null>(null);
  const [inspectState, setInspectState] = useState<{ trigger: ContextInspectTrigger; resetSignal: number } | null>(null);
  const inspectSeqRef = useRef(0);
  const activeInspectTrigger = inspectState?.resetSignal === resetSignal ? inspectState.trigger : null;
  useEffect(() => {
    lastSourceCaretRef.current = null;
    lastTargetCaretRef.current = null;
  }, [resetSignal]);
  useEffect(() => () => {
    lookupControllerRef.current?.abort();
    lookupControllerRef.current = null;
    knowledgeControllerRef.current?.abort();
    knowledgeControllerRef.current = null;
    concordanceControllerRef.current?.abort();
    concordanceControllerRef.current = null;
  }, []);

  const syncSuspended = useRef(false);
  const syncSuspendRaf = useRef<number | null>(null);
  const sourceEditor = useRef<EditorSurfaceHandle>(null);
  const targetEditor = useRef<EditorSurfaceHandle>(null);
  const fileBox = useRef<HTMLInputElement>(null);

  // Once mounted a reload can lose work, so a file that fails to load is only reported (lib/load-guard.ts).
  useEffect(() => {
    window.wuwatermStarted = true;
    const releaseKernel = retainSharedTextKernelClient();
    doc.activate();
    void doc.loadCapabilities();
    return () => { doc.dispose(); releaseKernel(); };
  }, [doc]);
  useEffect(() => { doc.setLang(lang); }, [doc, lang]);
  useEffect(() => { if (runtimeCapabilities !== null) doc.setCapabilities(runtimeCapabilities); }, [doc, runtimeCapabilities]);
  useEffect(() => () => { if (syncSuspendRaf.current !== null) cancelAnimationFrame(syncSuspendRaf.current); }, []);

  const suspendScrollSync = useCallback(() => {
    syncSuspended.current = true;
    if (syncSuspendRaf.current !== null) cancelAnimationFrame(syncSuspendRaf.current);
    syncSuspendRaf.current = requestAnimationFrame(() => {
      syncSuspendRaf.current = requestAnimationFrame(() => {
        syncSuspended.current = false;
        syncSuspendRaf.current = null;
      });
    });
  }, []);
  const handleEditorScroll = useCallback((origin: 'source' | 'target', ratio: number) => {
    if (!syncScroll || syncSuspended.current) return;
    const [owner, follower] = origin === 'source' ? [sourceEditor, targetEditor] : [targetEditor, sourceEditor];
    const draft = doc.getSnapshot().draft;
    const view = summary(draft);
    const reading = view?.info.linked ? owner.current?.reading({ ...draft, session: view.session, info: view.info }, origin) : undefined;
    follower.current?.setScrollRatio(ratio, reading);
  }, [doc, syncScroll]);

  const focusTargetEditor = useCallback(() => { targetEditor.current?.focus(); }, []);
  const showInspector = useCallback((tab: 'review' | 'terms' | 'memory') => {
    setInspectorOpen({ epoch: doc.getSnapshot().documentEpoch, open: true });
    setInspectorTab(tab);
  }, [doc]);
  const openTermsInspector = useCallback(() => { showInspector('terms'); }, [showInspector]);
  const revealTargetSpan = useCallback((span: Span) => {
    suspendScrollSync();
    targetEditor.current?.reveal(span);
  }, [suspendScrollSync]);
  const tm = useTmWorkspace({
    doc, resetSignal, latest, selfHosted,
    onFocusTarget: focusTargetEditor,
  });
  const termbase = useTermbaseWorkspace({
    doc, lang, quick, direction,
    onOpenTermsInspector: openTermsInspector,
  });
  const rev = useRevisionDialog({
    doc,
    onRevealTarget: revealTargetSpan,
  });

  const validInput = !longDocument && hasSourceContent && hasTargetContent;
  const reviewsClosed = pool.kind === 'success' && pool.data.reviews.remaining === 0;
  const checkInFlight = phase === 'loading' || translating || semanticRunActive;

  // Retain only dictionary pairs, never the query or Japanese/Korean surfaces. Clearing
  // the search field must not allow an already known official source to be overridden.
  const [lookupMatches, setLookupMatches] = useState<OfficialTermIndex['terms']>([]);
  const updateLookup = useCallback((next: QuickTermLookupPersisted) => {
    setLookupPersisted(next);
    const matches = next.mode === 'localized'
      ? next.localizedTerms?.kind === 'success' && !next.localizedTerms.stale
        ? filterExactLocalizedMatches(next.localizedTerms.data.matches) : null
      : next.terms.kind === 'success' && !next.terms.stale ? next.terms.data.matches : null;
    if (matches?.length) setLookupMatches(previous => {
      const combined = collectSessionOfficialTerms({ lookupMatches: [...previous, ...matches] }).terms;
      return combined.length === previous.length ? previous : combined;
    });
  }, []);

  const reviewTabActive = !quick && activeTab === 'review';
  const [consistencyState, setConsistencyState] = useState<ConsistencyScanState>(null);
  const [scanRetry, setScanRetry] = useState(0);
  const retryScan = useCallback(() => { setScanRetry(n => n + 1); }, []);
  const lastPreset = useRef(subtitleQaPreset);
  const lastRetry = useRef(scanRetry);
  const [scheduleSubtitle] = useState(createAutoScan);
  const [scheduleConsistency] = useState(createAutoScan);
  const hasConsistencyContent = !quick && hasSourceContent && hasTargetContent;
  const shouldScheduleConsistency = reviewTabActive && hasConsistencyContent;

  useEffect(() => {
    if (!quick && (structuredFormat !== null || longDocument)) {
      warmupTextKernel();
    }
  }, [quick, structuredFormat, longDocument]);

  useEffect(() => {
    if (quick || structuredFormat?.kind !== 'srt') return;
    const changedPreset = lastPreset.current !== subtitleQaPreset;
    lastPreset.current = subtitleQaPreset;
    let cancel = scheduleSubtitle(signal => doc.runSubtitleQa({ signal }), changedPreset ? 0 : undefined);
    const unsubscribe = doc.subscribeSelector(s => s.draft, () => {
      cancel();
      cancel = scheduleSubtitle(signal => doc.runSubtitleQa({ signal }));
    });
    return () => { unsubscribe(); cancel(); };
  }, [scheduleSubtitle, quick, doc, structuredFormat, documentEpoch, subtitleQaPreset]);

  useEffect(() => {
    if (!shouldScheduleConsistency) return;
    const retry = lastRetry.current !== scanRetry;
    lastRetry.current = scanRetry;
    const schedule = (delay?: number) => scheduleConsistency(async signal => {
      const snap = doc.getSnapshot();
      const { documentEpoch: epoch, sourceRevision, targetRevision, draft } = snap;
      const officialTerms = collectSessionOfficialTerms({
        reports: snap.reports,
        longRecords: snap.semantic.long.records,
        promptReferences: liveReferences(draft, snap.documentPromptReference, snap.segmentPromptReferences),
        lookupMatches,
      });
      const scanKey = {
        documentEpoch: epoch, sourceRevision, targetRevision, draft, scanRetry,
        termbaseEntries: termbase.termbaseEntries, lookupMatches,
      };
      try {
        const result = await scanConsistencyLqa(draft, {
          termbaseEntries: scanKey.termbaseEntries, officialTerms, signal,
        });
        if (!signal.aborted) setConsistencyState({ status: 'ready', ...scanKey, result });
      } catch {
        if (!signal.aborted) setConsistencyState({ status: 'error', ...scanKey });
      }
    }, delay);
    let cancel = schedule(retry ? 0 : undefined);
    const unsubscribe = doc.subscribeSelector(
      s => ({
        draft: s.draft,
        reports: s.reports,
        longRecords: s.semantic.long.records,
        docRef: s.documentPromptReference,
        segRefs: s.segmentPromptReferences,
      }),
      () => { cancel(); cancel = schedule(); },
      shallowEqual,
    );
    return () => { unsubscribe(); cancel(); };
  }, [shouldScheduleConsistency, doc, scheduleConsistency, scanRetry, termbase.termbaseEntries, lookupMatches]);

  if (consistencyState && (!hasConsistencyContent || consistencyState.documentEpoch !== documentEpoch)) {
    setConsistencyState(null);
  }
  const sidebarUnsaved = useMemo(() => ({
    termbase: termbase.termbaseDirty,
    memory: tm.tmDirty,
    pendingReview: (lookupPersisted.pendingReview?.length ?? 0) > 0,
  }), [termbase.termbaseDirty, tm.tmDirty, lookupPersisted.pendingReview]);

  const draftView = useLocalDraftView();
  const [localDraftSavedCanonical, setLocalDraftSavedCanonical] = useState<string | null>(null);
  const { canonicalHash, saveView, setPendingLeaveUrl, leaveDialog, stayLeaveButton, leaveAnyway } = useCanonicalAndLeaveGuard({
    doc, holdsWork,
    importedCanonical, downloadedCanonical, localDraftSavedCanonical, checkInFlight, sidebarUnsaved,
  });
  const localDraft = useLocalDraft({
    doc, quick, documentEpoch, holdsWork, canonicalHash,
    onSavedCanonicalChange: setLocalDraftSavedCanonical,
    onNeedsConfirm: (workfile, localRecord) => setPendingImport({ kind: 'workfile', workfile, localRecord }),
  }, draftView);
  const manuscriptSavedLocally = localDraftSavedCanonical !== null && canonicalHash !== null && localDraftSavedCanonical === canonicalHash;

  const m = msg(lang);
  const w = m.workspace;
  const { saveStateText, noticeText, errorTextValue, errorDetails } = formatWorkspaceStatus({
    lang, saveView, manuscriptSavedLocally, contextTrimmed, error, sourceLength: sourceLengthForError,
    notice: reviewOpen && notice === 'sem:translateRunDone' ? null : notice,
  });

  useEffect(() => {
    if (pendingImport !== null) {
      if (!importDialog.current?.open) importDialog.current?.showModal();
      keepImportButton.current?.focus();
    } else importDialog.current?.close();
  }, [pendingImport]);

  const toggleMarkdownPreview = useCallback(() => {
    const sourceRatio = sourceEditor.current?.scrollRatio() ?? null;
    const targetRatio = targetEditor.current?.scrollRatio() ?? null;
    setMarkdownPreview(prev => !prev);
    requestAnimationFrame(() => {
      if (sourceRatio !== null) sourceEditor.current?.setScrollRatio(sourceRatio);
      if (targetRatio !== null) targetEditor.current?.setScrollRatio(targetRatio);
    });
  }, []);
  const { setTmCursor } = tm;
  const jumpTo = useCallback((side: 'source' | 'target', span: Span) => {
    setTmCursor({ kind: 'offset', side, offset: span.start });
    suspendScrollSync();
    if (markdownPreview) {
      setMarkdownPreview(false);
      requestAnimationFrame(() => {
        suspendScrollSync();
        (side === 'source' ? sourceEditor : targetEditor).current?.reveal(span);
      });
      return;
    }
    (side === 'source' ? sourceEditor : targetEditor).current?.reveal(span);
  }, [setTmCursor, suspendScrollSync, markdownPreview]);
  const editSide = useCallback((side: 'source' | 'target') => (value: string, edit: EditorEdit) =>
    doc.editText(side, value, {
      ...(edit.composing ? { composing: true } : {}),
      ...(edit.typed ? { typed: edit.typed } : {}),
      ...(edit.eol ? { eol: edit.eol } : {}),
    }), [doc]);
  const insertTerm = useCallback((text: string) => {
    const cur = doc.getSnapshot().draft.source;
    doc.editText('source', cur ? cur + ' ' + text : text);
    sourceEditor.current?.focus();
  }, [doc]);
  const insertConcordanceTarget = useCallback((snippet: string) => {
    if (!snippet) return;
    const cur = doc.getSnapshot().draft.target;
    const selected = targetEditor.current?.selection() ?? null;
    let nextTarget: string;
    let nextCaretPrefix: string | null = null;
    if (selected) {
      const from = scalarToUtf16(cur, selected.start);
      const to = scalarToUtf16(cur, selected.end);
      if (from !== null && to !== null && from <= to) {
        const before = cur.slice(0, from);
        nextTarget = before + snippet + cur.slice(to);
        nextCaretPrefix = before + snippet;
      } else {
        nextTarget = cur ? `${cur} ${snippet}` : snippet;
        nextCaretPrefix = nextTarget;
      }
    } else if (lastTargetCaretRef.current !== null && cur.length > 0) {
      const at = scalarToUtf16(cur, lastTargetCaretRef.current);
      if (at !== null && at >= 0 && at <= cur.length) {
        const before = cur.slice(0, at);
        nextTarget = before + snippet + cur.slice(at);
        nextCaretPrefix = before + snippet;
      } else {
        nextTarget = `${cur} ${snippet}`;
        nextCaretPrefix = nextTarget;
      }
    } else if (!cur) {
      nextTarget = snippet;
      nextCaretPrefix = nextTarget;
    } else {
      const needsSpace = !/[\s\u3000]$/.test(cur) && !/^[\s\u3000]/.test(snippet) && /[A-Za-z0-9]$/.test(cur) && /^[A-Za-z0-9]/.test(snippet);
      nextTarget = needsSpace ? `${cur} ${snippet}` : `${cur}${snippet}`;
      nextCaretPrefix = nextTarget;
    }
    const nextCaret = nextCaretPrefix !== null ? scalarOffset(scalarLength(nextCaretPrefix)) : null;
    if (nextCaret !== null) {
      lastTargetCaretRef.current = nextCaret;
      targetEditor.current?.setCaret(nextCaret, nextTarget);
    }
    doc.editText('target', nextTarget, { coalesce: false });
    targetEditor.current?.focus();
  }, [doc]);

  const semanticOn = !!capabilities?.includes('semantic-review-v1');
  const knowledgeOn = !!capabilities?.includes(CAPABILITY_KNOWLEDGE_RETRIEVAL);
  const knowledgeInspectOn = !!capabilities?.includes(CAPABILITY_KNOWLEDGE_INSPECT);
  const localizedTermsOn = !!capabilities?.includes(CAPABILITY_LOCALIZED_TERMS);
  const localizedTermsCandidatesOn = localizedTermsOn && !!capabilities?.includes(CAPABILITY_LOCALIZED_TERMS_CANDIDATES);
  const promptRefsOn = !!capabilities?.includes(CAPABILITY_PROMPT_REFERENCES);
  const contextOn = !!capabilities?.includes(CAPABILITY_DOCUMENT_TRANSLATION);

  const [lookupOrigin, setLookupOrigin] = useState<{ draft: Draft; side: 'source' | 'target'; span: Span } | null>(null);
  useEffect(() => {
    if (!lookupOrigin) return;
    return doc.subscribeSelector(s => s.draft, next => {
      if (next !== lookupOrigin.draft) setLookupOrigin(null);
    });
  }, [doc, lookupOrigin]);
  const lookupSelection = useCallback((preferred: 'source' | 'target') => {
    const spans = { source: sourceEditor.current?.selection(), target: targetEditor.current?.selection() };
    const side = spans[preferred] ? preferred : preferred === 'source' ? 'target' : 'source';
    const span = spans[side];
    const query = span?.text.trim() ?? '';
    const sourceLang = /[ぁ-ヿ]/u.test(query) ? 'ja' : /[가-힣]/u.test(query) ? 'ko'
      : /\p{Script=Han}/u.test(query) ? 'zh' : 'en';
    lookupRequestManager.set(null);
    setLookupOrigin(span ? { draft: doc.getSnapshot().draft, side, span } : null);
    showInspector('terms');
    setLookupPersisted(prev => ({
      seeded: true, query, sourceLang, mode: localizedTermsOn ? 'localized' : 'bilingual',
      terms: { kind: 'idle' }, localizedTerms: { kind: 'idle' }, pendingReview: prev.pendingReview,
    }));
    requestAnimationFrame(() => {
      const input = document.querySelector<HTMLInputElement>('#term-query');
      input?.focus();
      if (query && input?.value === query && Array.from(query).length <= 200
        && (localizedTermsOn || sourceLang === 'zh' || sourceLang === 'en')) input.form?.requestSubmit();
    });
  }, [doc, lookupRequestManager, showInspector, localizedTermsOn]);
  const openContextInspect = useCallback((input: {
    surface: string;
    side: 'source' | 'target';
    span: Span | null;
    anchorRect: ContextInspectTrigger['anchorRect'];
    targetSpan?: Span;
  }) => {
    const cleaned = input.surface.trim();
    if (!cleaned || Array.from(cleaned).length > 200) return;
    inspectSeqRef.current += 1;
    setInspectState({
      resetSignal,
      trigger: {
        key: inspectSeqRef.current,
        draft: doc.getSnapshot().draft,
        surface: cleaned,
        side: input.side,
        span: input.span,
        anchorRect: input.anchorRect,
        targetSpan: input.targetSpan,
      },
    });
  }, [doc, resetSignal]);
  const inspectSelection = useCallback((preferred: 'source' | 'target') => {
    const spans = { source: sourceEditor.current?.selection() ?? null, target: targetEditor.current?.selection() ?? null };
    const side = spans[preferred] ? preferred : (spans[preferred === 'source' ? 'target' : 'source'] ? (preferred === 'source' ? 'target' : 'source') : preferred);
    let span = spans[side];
    if (!span) {
      const liveDraft = doc.getSnapshot().draft;
      const sideText = side === 'source' ? liveDraft.source : liveDraft.target;
      const caret = side === 'source' ? lastSourceCaretRef.current : lastTargetCaretRef.current;
      // Explicit lookup at the end of a short name includes its spaces.
      // A selection always wins, including a single occurrence on the target.
      const text = sideText.trim();
      if (quick && side === 'source' && text && scalarLength(text) <= 32
        && (caret === null || caret === scalarLength(sideText)) && !/[。，,！？!?；;：:\n\r]/u.test(text)) {
        openContextInspect({ surface: text, side, span: null, anchorRect: null });
        return;
      }
      if (caret !== null) span = extractWordAtCaret(sideText, caret);
    }
    const surface = span?.text.trim() ?? '';
    if (!surface || scalarLength(surface) > 200) {
      if (quick) document.querySelector<HTMLInputElement>('#term-query')?.focus();
      return;
    }
    // Both selections are explicit. Use the target only for this preview,
    // never to infer an alignment or change the manuscript on lookup.
    const picked = side === 'source' && spans.source && spans.target;
    const targetSpan = picked && picked.end - picked.start <= 200 && !/[\r\n]/.test(picked.text)
      ? picked : undefined;
    openContextInspect({ surface, side, span, anchorRect: null, targetSpan });
  }, [doc, quick, openContextInspect]);

  const {
    sourceHighlights, targetHighlights, omittedHighlights, highlightsDraftRef,
  } = useWorkspaceHighlights(doc, { quick, activeSemanticId, lang });

  const handleHighlightClick = useCallback((side: 'source' | 'target', info: EditorHighlightClickInfo) => {
    const surface = (info.highlight.expectedText ?? info.highlight.title ?? '').trim();
    if (!surface) return;
    openContextInspect({
      surface,
      side,
      span: { start: info.highlight.start, end: info.highlight.end, text: surface },
      anchorRect: info.anchorRect,
      targetSpan: !quick && highlightsDraftRef.current === doc.getSnapshot().draft ? info.highlight.targetSpan : undefined,
    });
  }, [openContextInspect, doc, quick, highlightsDraftRef]);
  const openConcordanceFromSelection = useCallback(() => {
    const activeEl = typeof document !== 'undefined' ? document.activeElement : null;
    const targetFocused = Boolean(activeEl && activeEl.closest?.('[data-editor-id="review-target"], #review-target'));
    const sourceSel = sourceEditor.current?.selection()?.text.trim() ?? '';
    const targetSel = targetEditor.current?.selection()?.text.trim() ?? '';
    let picked = '';
    let scope: 'both' | 'source' | 'target' | undefined;
    if (targetFocused && targetSel) {
      picked = targetSel;
      scope = 'target';
    } else if (sourceSel) {
      picked = sourceSel;
      scope = 'source';
    } else if (targetSel) {
      picked = targetSel;
      scope = 'target';
    } else if (typeof window !== 'undefined') {
      picked = window.getSelection()?.toString().trim() ?? '';
    }
    setConcordanceOpen(true);
    if (!quick) showInspector('memory');
    concordanceSeedSeq.current += 1;
    setConcordanceSeed({
      key: concordanceSeedSeq.current,
      query: picked,
      ...(scope ? { scope } : {}),
    });
  }, [quick, showInspector]);
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (!event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
      if (document.querySelector('dialog[open]')) return;
      if (event.code === 'KeyK') {
        event.preventDefault();
        openConcordanceFromSelection();
      } else if (event.code === 'KeyI') {
        event.preventDefault();
        const activeEl = typeof document !== 'undefined' ? document.activeElement : null;
        const preferred = activeEl && activeEl.closest?.('[data-editor-id="review-target"], #review-target') ? 'target' : 'source';
        inspectSelection(preferred);
      }
    };
    document.addEventListener('keydown', onKeyDown);
    return () => document.removeEventListener('keydown', onKeyDown);
  }, [openConcordanceFromSelection, inspectSelection]);
  const moveQueryToSource = useCallback((text: string) => {
    if (!text.trim()) return;
    if (doc.replacementNeedsConfirm(canonicalHash)) { setPendingImport({ kind: 'query', text }); return; }
    doc.replaceWithText(text, 'movedQuery');
    sourceEditor.current?.focus();
  }, [doc, canonicalHash]);
  const replaceWithText = useCallback((text: string, noticeValue?: string) => {
    importDialog.current?.close(); setPendingImport(null); doc.replaceWithText(text, noticeValue);
  }, [doc]);
  const replaceWithWorkfile = useCallback((workfile: PendingWorkfile) => {
    importDialog.current?.close(); setPendingImport(null); doc.replaceWithWorkfile(workfile);
  }, [doc]);
  const replaceWithStructured = useCallback((structured: PendingStructuredImport) => {
    importDialog.current?.close(); setPendingImport(null); doc.replaceWithStructured(structured);
  }, [doc]);
  const importFile = useCallback(async (file?: File) => {
    const outcome = await doc.importFile(file, { cachedCanonicalHash: canonicalHash });
    if (outcome.status === 'needs_confirm_text') setPendingImport({ kind: 'text', text: outcome.pendingText });
    else if (outcome.status === 'needs_confirm_workfile') setPendingImport({ kind: 'workfile', workfile: outcome.pendingWorkfile });
    else if (outcome.status === 'needs_confirm_structured') setPendingImport({ kind: 'structured', structured: outcome.pendingStructured });
  }, [doc, canonicalHash]);
  const copyTranslation = useCallback(async () => {
    const { draft: { target }, targetRevision: startRev } = doc.getSnapshot();
    try {
      await navigator.clipboard.writeText(target);
      if (doc.getSnapshot().targetRevision === startRev) setCopy({ targetRevision: startRev, result: 'done' });
    } catch {
      if (doc.getSnapshot().targetRevision === startRev) setCopy({ targetRevision: startRev, result: 'failed' });
    }
  }, [doc]);
  const save = useCallback((resolveConflicts: boolean) => {
    doc.save({
      resolveConflicts,
      download: downloadFile,
      cachedCanonicalHash: !resolveConflicts ? canonicalHash : null,
      asyncDigest: true,
    });
  }, [doc, canonicalHash]);
  const exportProseTxt = useCallback(() => {
    const out = doc.exportProseTxt();
    downloadFile(out.filename, out.content, out.mimeType);
  }, [doc]);

  const reviewBadgeCount = useReviewBadgeCount(doc, {
    quick,
    consistencyState,
    scanRetry,
    termbaseEntries: termbase.termbaseEntries,
    lookupMatches,
    panelAttention,
  });

  const { setTermbaseOpen } = termbase;
  const { setTmOpen } = tm;
  const selectInspectorTab = useCallback((tab: 'review' | 'terms' | 'memory') => {
    showInspector(tab);
    if (tab === 'terms') setTermbaseOpen(true);
    if (tab === 'memory') {
      if (cursor.current) {
        setTmCursor({ kind: 'offset', ...cursor.current });
        cursor.current = null;
      }
      setTmOpen(true);
    }
  }, [showInspector, setTermbaseOpen, setTmOpen, setTmCursor]);
  // From the editor side: on a narrow screen the panel is below the manuscript, so bring it up.
  const openPanel = useCallback((tab: 'review' | 'terms' | 'memory') => {
    selectInspectorTab(tab);
    requestAnimationFrame(() => {
      const panel = document.getElementById('workspace-inspector');
      if (!panel || panel.hidden) return;
      const stacked = window.matchMedia('(max-width: 1039px)').matches;
      panel.scrollIntoView({ block: stacked ? 'start' : 'nearest' });
      if (stacked) panel.querySelector<HTMLElement>('[role="tab"][aria-selected="true"]')?.focus({ preventScroll: true });
    });
  }, [selectInspectorTab]);

  // Ensure skip-link and topbar `#terms-title` jumps always reveal and focus `#terms-title`
  // even in manuscript mode when `#inspector-panel-terms` is hidden behind another tab.
  useEffect(() => {
    const focusTermsTitle = () => {
      if (!quick) selectInspectorTab('terms');
      requestAnimationFrame(() => {
        const heading = document.getElementById('terms-title');
        heading?.scrollIntoView({ block: 'start', inline: 'nearest' });
        heading?.focus({ preventScroll: true });
      });
    };
    const onHashChange = () => {
      if (window.location.hash === '#terms-title') focusTermsTitle();
    };
    const onAnchorClick = (event: MouseEvent) => {
      if (!(event.target instanceof Element)) return;
      const anchor = event.target.closest('a[href="#terms-title"]');
      if (!anchor) return;
      focusTermsTitle();
    };
    window.addEventListener('hashchange', onHashChange);
    document.addEventListener('click', onAnchorClick);
    return () => {
      window.removeEventListener('hashchange', onHashChange);
      document.removeEventListener('click', onAnchorClick);
    };
  }, [quick, selectInspectorTab]);

  const onReturnToSelection = useMemo(() => (lookupOrigin ? () => {
    lookupRequestManager.set(null);
    setLookupPersisted(prev => ({ ...prev, terms: prev.terms.kind === 'loading' ? { kind: 'idle' } : prev.terms,
      localizedTerms: prev.localizedTerms?.kind === 'loading' ? { kind: 'idle' } : prev.localizedTerms }));
    jumpTo(lookupOrigin.side, lookupOrigin.span);
    setLookupOrigin(null);
  } : undefined), [lookupOrigin, lookupRequestManager, jumpTo]);
  const { loadSelfhostTm } = tm;
  const onRetryLoadTm = useMemo(
    () => (selfHosted ? () => { void loadSelfhostTm(); } : undefined),
    [selfHosted, loadSelfhostTm],
  );
  const onSelectTmSegment = useCallback(
    (index: number) => { cursor.current = null; setTmCursor({ kind: 'index', index }); },
    [setTmCursor],
  );
  const onAutoPropagateOnConfirmChange = useCallback(
    (enabled: boolean) => { doc.setAutoPropagateOnConfirm(enabled); },
    [doc],
  );

  const sharedTools = useMemo<SharedToolsProps>(() => ({
    doc,
    quick,
    effectiveTermbaseDirection: termbase.effectiveTermbaseDirection,
    localizedTermsOn, localizedTermsCandidatesOn,
    lookupPersisted, onLookupPersistedChange: updateLookup, lookupRequestManager, lookupMatches,
    onReturnToSelection,
    onSeedLocalizedTermbase: termbase.seedLocalizedTermbaseDraft,
    knowledgeOn, knowledgePersisted, onKnowledgePersistedChange: setKnowledgePersisted, knowledgeRequestManager,
    onInsertTerm: insertTerm, onMoveQueryToSource: moveQueryToSource,
    termbaseEntries: termbase.termbaseEntries, onTermbaseEntriesChange: termbase.setTermbaseEntries,
    onTermbaseSavedBaseline: termbase.markTermbaseSaved,
    termbaseOpen: termbase.termbaseOpen, onTermbaseOpenChange: termbase.setTermbaseOpen,
    termbaseDraftSeed: termbase.termbaseDraftSeed, termbaseFeedback: termbase.termbaseFeedback,
    myTermsPersisted, onMyTermsPersistedChange: setMyTermsPersisted,
    tmCursorStore: tm.tmCursorStore,
    hasBothTexts: hasSource && hasTarget,
    reviewPairs,
    currentTermsDbRevision: tm.tmDisplayBasis.currentTermsDbRevision, currentGameVersion: tm.tmDisplayBasis.currentGameVersion,
    getDisplayTmBasis: tm.getDisplayTmBasis, getConfirmTmBasis: tm.getConfirmTmBasis,
    tmDictionaryStatus: tm.tmDictionaryStatus, selfHosted, tmStorageState: tm.tmStorageState,
    onRetryLoadTm,
    tmPersistence: tm.tmPersistence, tmEntries: tm.tmEntries, onTmEntriesChange: tm.setTmEntries,
    onTmSavedBaseline: tm.markTmSaved,
    onApplyMemorySuggestion: tm.applyMemorySuggestion, onSelectTmSegment,
    tmOpen: tm.tmOpen, onTmOpenChange: tm.setTmOpen,
    concordanceOpen, onConcordanceOpenChange: setConcordanceOpen,
    concordanceSeed, concordancePersisted, onConcordancePersistedChange: setConcordancePersisted,
    concordanceRequestManager, onInsertConcordanceTarget: insertConcordanceTarget,
    documentEpoch,
    getSnapshotStamp: tm.getSnapshotStamp,
    getTermPromoteContext: tm.getTermPromoteContext,
    onConfirmedTmSegment: tm.handleConfirmedSegment,
    autoPropagateOnConfirm,
    onAutoPropagateOnConfirmChange,
    onPromoteTerm: termbase.promoteToTermbase,
  }), [
    doc, quick,
    termbase.effectiveTermbaseDirection,
    localizedTermsOn, localizedTermsCandidatesOn,
    lookupPersisted, updateLookup, lookupRequestManager, lookupMatches,
    onReturnToSelection,
    termbase.seedLocalizedTermbaseDraft,
    knowledgeOn, knowledgePersisted, knowledgeRequestManager,
    insertTerm, moveQueryToSource,
    termbase.termbaseEntries, termbase.setTermbaseEntries,
    termbase.markTermbaseSaved,
    termbase.termbaseOpen, termbase.setTermbaseOpen,
    termbase.termbaseDraftSeed, termbase.termbaseFeedback,
    myTermsPersisted,
    tm.tmCursorStore, hasSource, hasTarget, reviewPairs,
    tm.tmDisplayBasis.currentTermsDbRevision, tm.tmDisplayBasis.currentGameVersion,
    tm.getDisplayTmBasis, tm.getConfirmTmBasis,
    tm.tmDictionaryStatus, selfHosted, tm.tmStorageState,
    onRetryLoadTm,
    tm.tmPersistence, tm.tmEntries, tm.setTmEntries,
    tm.markTmSaved,
    tm.applyMemorySuggestion, onSelectTmSegment,
    tm.tmOpen, tm.setTmOpen,
    concordanceOpen,
    concordanceSeed, concordancePersisted,
    concordanceRequestManager, insertConcordanceTarget,
    documentEpoch,
    tm.getSnapshotStamp,
    tm.getTermPromoteContext,
    tm.handleConfirmedSegment,
    autoPropagateOnConfirm,
    onAutoPropagateOnConfirmChange,
    termbase.promoteToTermbase,
  ]);

  const translateAll = useCallback(() => {
    setCopy(null);
    const { draft } = doc.getSnapshot();
    const closed = doc.translationClosed(runtime.getSnapshot().pool);
    if (doc.retranslationNeedsConfirm()) setPendingImport({ kind: 'retranslate', own: doc.retranslationReplaces(), draft });
    else if (draftHasTargetContent(draft)) void doc.retranslate({ translationClosed: closed });
    else void doc.translateInReview({ translationClosed: closed });
  }, [doc, runtime]);
  const translateSegment = useCallback((view: PairView | TranslationPart) => {
    if (doc.retranslationNeedsConfirm(view)) setPendingImport({ kind: 'retranslate', own: doc.retranslationReplaces(view), segment: view, draft: doc.getSnapshot().draft });
    else void doc.translatePair(view);
  }, [doc]);

  const onToggleEditorLayout = useCallback(() => setEditorLayout(prev => (prev === 'split' ? 'stacked' : 'split')), []);
  const onToggleSyncScroll = useCallback(() => setSyncScroll(value => !value), []);
  const { promoteSelectionToTermbase } = termbase;
  const onPromoteSelection = useCallback(
    () => promoteSelectionToTermbase(() => sourceEditor.current?.selection() ?? null, () => targetEditor.current?.selection() ?? null),
    [promoteSelectionToTermbase],
  );
  const onSubmit = useCallback((e: FormEvent) => {
    e.preventDefault();
    setAskedToCheck(projection(doc.getSnapshot().draft).info);
    openPanel('review');
    void doc.check(true, { reviewsClosed });
    // The check button gives way to the panel's own button, which takes over the focus.
    requestAnimationFrame(() => document.querySelector<HTMLElement>('[data-testid="review-toggle"]')?.focus({ preventScroll: true }));
  }, [doc, openPanel, reviewsClosed]);
  const onToggleReview = useCallback(() => {
    if (reviewOpen) { setInspectorOpen({ epoch: documentEpoch, open: false }); return; }
    setAskedToCheck(projection(doc.getSnapshot().draft).info);
    openPanel('review');
  }, [reviewOpen, documentEpoch, doc, openPanel]);
  const onCursorChange = useCallback((side: 'source' | 'target', offset: ScalarOffset) => {
    if (side === 'source') lastSourceCaretRef.current = offset;
    if (side === 'target') lastTargetCaretRef.current = offset;
    const liveMemory = quick || (reviewOpen && inspectorTab === 'memory');
    cursor.current = liveMemory ? null : { side, offset };
    if (liveMemory) setTmCursor(prev => (prev?.kind === 'offset' && prev.side === side && prev.offset === offset ? prev : { kind: 'offset', side, offset }));
  }, [quick, reviewOpen, inspectorTab, setTmCursor]);
  const onCopyTranslation = useCallback(() => { void copyTranslation(); }, [copyTranslation]);
  const onImportFile = useCallback((file?: File) => { void importFile(file); }, [importFile]);
  const { deleteOwnDraft } = localDraft;
  const onClearDraft = useCallback(() => {
    if (!doc.clearDraft()) return;
    // Starting another quick message leaves a previously saved manuscript available for recovery.
    if (!quick) deleteOwnDraft();
    sourceEditor.current?.focus();
  }, [doc, quick, deleteOwnDraft]);
  const onExportTxt = useCallback(() => {
    const out = doc.exportTxt();
    downloadFile(out.filename, out.content, out.mimeType);
  }, [doc]);
  const onExportStructured = useCallback((bilingual?: boolean) => {
    void doc.exportStructured({ bilingual }).then(out => {
      if (out) downloadFile(out.filename, out.content, out.mimeType);
    });
  }, [doc]);
  const onExportProofsheet = useCallback((delimiter?: ',' | '\t') => {
    const snap = doc.getSnapshot();
    const liveLayer1 = quick ? EMPTY_LAYER1 : structureViews(snap.draft, snap.structure);
    const scanLive = consistencyState !== null
      && hasConsistencyContent
      && isSegmentRowSnapshotCurrent(snap, consistencyState)
      && consistencyState.scanRetry === scanRetry
      && consistencyState.termbaseEntries === termbase.termbaseEntries
      && consistencyState.lookupMatches === lookupMatches;
    const proofsheetStamp: SegmentRowSnapshotStamp = scanLive && consistencyState !== null
      ? captureSegmentRowSnapshotStamp(consistencyState)
      : captureSegmentRowSnapshotStamp(snap);
    const proofsheetStale = !isSegmentRowSnapshotCurrent(snap, proofsheetStamp)
      || (hasConsistencyContent && !scanLive);
    void doc.exportProofsheet({
      delimiter: delimiter ?? ',',
      headerLocale: lang === 'zh' ? 'zh' : 'en',
      consistencyScan: scanLive && consistencyState?.status === 'ready' ? consistencyState.result : EMPTY_CONSISTENCY,
      layer1: liveLayer1,
      notesStale: proofsheetStale,
      notesStamp: proofsheetStamp,
      lang,
    }).then(out => {
      if (out) downloadFile(out.filename, out.content, out.mimeType);
    });
  }, [doc, quick, consistencyState, hasConsistencyContent, scanRetry, termbase.termbaseEntries, lookupMatches, lang]);
  const onChangeStructuredColumns = useCallback((sourceCol: number, targetCol: number) => {
    void doc.setStructuredCsvColumns(sourceCol, targetCol).then(outcome => {
      if (outcome.status === 'needs_confirm') {
        setPendingImport({ kind: 'structured_columns', structured: outcome.pendingStructured });
      }
    });
  }, [doc]);
  const onExportResult = useCallback(() => {
    const out = doc.exportResult();
    downloadFile(out.filename, out.content, out.mimeType);
  }, [doc]);
  const onExportMarkdown = useCallback(() => {
    const out = doc.exportMarkdown(lang);
    downloadFile(out.filename, out.content, out.mimeType);
  }, [doc, lang]);
  const onRevealInspector = useMemo(
    () => (reviewOpen ? undefined : () => showInspector('review')),
    [reviewOpen, showInspector],
  );
  const localDraftProp = useMemo(
    () => (localDraft.status === 'saved' && holdsWork && !manuscriptSavedLocally
      ? { ...localDraft, status: 'saving' as const } : localDraft),
    [localDraft, holdsWork, manuscriptSavedLocally],
  );

  return <section className="document-workspace" data-mode={workspaceMode} aria-labelledby="workspace-title">
    <WorkspaceDialogs
      lang={lang} direction={direction} phase={phase} translating={translating}
      holdsWork={holdsWork} saveView={saveView} manuscriptSavedLocally={manuscriptSavedLocally} sidebarUnsaved={sidebarUnsaved} error={error} errorTextValue={errorTextValue}
      revision={rev.revision} revisionDialog={rev.revisionDialog} fragmentBox={rev.fragmentBox}
      onUpdateRevision={rev.updateRevision} onCancelRevision={() => rev.cancelRevision()} onConfirmRevision={rev.confirmRevision}
      leaveDialog={leaveDialog} stayLeaveButton={stayLeaveButton} onDismissLeave={() => setPendingLeaveUrl(null)}
      onSave={save} onExportProseTxt={exportProseTxt} onLeaveAnyway={leaveAnyway}
      pendingImport={pendingImport} importDialog={importDialog} keepImportButton={keepImportButton}
      onCancelImport={() => setPendingImport(null)}
      onConfirmImport={pending => {
        if (pending.kind === 'retranslate') {
          importDialog.current?.close();
          setPendingImport(null);
          if (doc.getSnapshot().draft !== pending.draft || doc.translationClosed(pool, pending.segment)) return;
          void (pending.segment ? doc.translatePair(pending.segment, pending.draft) : doc.retranslate());
        }
        else if (pending.kind === 'text') replaceWithText(pending.text);
        else if (pending.kind === 'query') { replaceWithText(pending.text, 'movedQuery'); sourceEditor.current?.focus(); }
        else if (pending.kind === 'structured' || pending.kind === 'structured_columns') replaceWithStructured(pending.structured);
        else {
          replaceWithWorkfile(pending.workfile);
          if (pending.localRecord) localDraft.markConfirmedRestore(pending.localRecord);
        }
      }}
    />
    <header className="workspace-head">
      <div className="workspace-heading">
        <h1 id="workspace-title" tabIndex={-1}>{m.hero.title}<span>{m.hero.titleAccent}</span></h1>
      </div>
      <div className="mode-switch" role="group" aria-label={w.modeAria}>
        <button type="button" aria-pressed={quick} disabled={!quick && longDocument} title={!quick && longDocument ? w.modeQuickLocked : undefined} onClick={() => doc.setWorkspaceMode('quick')}>{w.modeQuick}</button>
        <button type="button" aria-pressed={!quick} onClick={() => doc.setWorkspaceMode('manuscript')}>{w.modeManuscript}</button>
      </div>
    </header>
    <div className="workspace-grid">
      <div className="manuscript-workspace">
        <WorkspaceEditorPane onJumpTo={jumpTo} onTranslateSegment={translateSegment}
          pairingOpen={pairingFor === resetSignal} setPairing={setPairing}
          lang={lang} doc={doc} pool={pool} quick={quick}
          promptRefsOn={promptRefsOn} contextOn={contextOn} semanticOn={semanticOn}
          validInput={validInput} reviewsClosed={reviewsClosed}
          semanticRunActive={semanticRunActive} holdsWork={holdsWork} basisChanged={basisChanged}
          copied={copied} saveStateText={saveStateText}
          localDraft={localDraftProp}
          noticeText={noticeText} errorTextValue={errorTextValue} errorDetails={errorDetails}
          termbaseFeedback={termbase.termbaseFeedback} editorLayout={editorLayout}
          onToggleEditorLayout={onToggleEditorLayout}
          syncScroll={syncScroll} onToggleSyncScroll={onToggleSyncScroll}
          markdownPreview={markdownPreview} onToggleMarkdownPreview={toggleMarkdownPreview}
          onLookupSelection={lookupSelection}
          onInspectSelection={inspectSelection}
          onHighlightClick={handleHighlightClick}
          onPromoteSelection={onPromoteSelection}
          onConcordanceSelection={openConcordanceFromSelection}
          sourceHighlights={sourceHighlights} targetHighlights={targetHighlights} omittedHighlights={omittedHighlights}
          sourceEditor={sourceEditor} targetEditor={targetEditor} fileBox={fileBox}
          onSubmit={onSubmit}
          reviewOpen={reviewOpen} reviewCount={reviewBadgeCount} onOpenPanel={openPanel}
          manualSplits={showMismatch ? panelAttention.manualSplits : 0}
          manualDetail={showMismatch ? panelAttention.manualDetail : null}
          onToggleReview={onToggleReview}
          hasPersonalEntries={termbase.termbaseEntries.length + tm.tmEntries.length > 0}
          onTranslate={translateAll}
          onEditorScroll={handleEditorScroll}
          onCursorChange={onCursorChange}
          onEditSide={editSide} onCopyTranslation={onCopyTranslation}
          onImportFile={onImportFile}
          onClearDraft={onClearDraft}
          onSave={save} onExportProseTxt={exportProseTxt}
          onExportTxt={onExportTxt}
          onExportStructured={onExportStructured}
          onExportProofsheet={onExportProofsheet}
          onChangeStructuredColumns={onChangeStructuredColumns}
          onExportResult={onExportResult}
          onExportMarkdown={onExportMarkdown}
        />
        {!quick && <WorkspaceInspector
          lang={lang} doc={doc} pool={pool} inspectorTab={activeTab}
          open={reviewOpen} onReveal={onRevealInspector} onAttentionChange={reportAttention}
          onSelectTab={selectInspectorTab} reviewBadgeCount={reviewBadgeCount}
          validInput={validInput} reviewsClosed={reviewsClosed}
          consistencyState={consistencyState} scanRetry={scanRetry} retryScan={retryScan}
          onJumpTo={jumpTo} onOpenRevision={rev.openRevision}
          onPromoteToTermbase={termbase.promoteToTermbase} onActiveSemanticChange={setActiveSemanticId}
          tmBatchBusy={tm.tmBatchBusy}
          onTranslateSegment={translateSegment}
          onConfirmSegment={tm.confirmSegment} onBatchConfirmSegments={tm.batchConfirmSegments}
          tools={sharedTools}
        />}
      </div>
      {quick && <WorkspaceQuickSide tools={sharedTools} />}
    </div>
    <RuntimeStatus saveView={saveView} reportCommit={latest?.report.dictionary.source_commit ?? null} />
    {activeInspectTrigger && (
      <ContextPopoverBridge
        key={activeInspectTrigger.key}
        doc={doc}
        lang={lang}
        trigger={activeInspectTrigger}
        direction={direction}
        autoDirection={autoDirection}
        quick={quick}
        promptRefsOn={promptRefsOn}
        knowledgeInspectOn={knowledgeInspectOn}
        knowledgeQueryOn={knowledgeOn}
        termbaseEntries={termbase.termbaseEntries}
        tmEntries={tm.tmEntries}
        onClose={() => setInspectState(null)}
        onJumpTo={jumpTo}
        onPromoteToTermbase={termbase.promoteToTermbase}
      />
    )}
  </section>;
}

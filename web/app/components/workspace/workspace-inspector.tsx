'use client';

import {
  memo, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore,
  type ComponentProps, type Dispatch, type KeyboardEvent, type MutableRefObject, type ReactNode, type SetStateAction,
} from 'react';
import {
  collectSessionOfficialTerms,
  type ConsistencyPropagationRequest,
  type ConsistencyScanResult,
  type OfficialTermIndex,
} from '../../../lib/consistency-lqa';
import { directionOf } from '../../../lib/direction.js';
import { hasSourceContent, hasTargetContent, hasTargetText, sourceChars, targetChars } from '../../../lib/draft-ownership';
import { isLong, sessionReviewFeatures } from '../../../lib/long-review';
import { compareReports, type reconcileChoices } from '../../../lib/manuscript.js';
import { fill, msg } from '../../../lib/messages';
import { FILTERS, filterFindings, findingVerdictCounts, reconcileActiveId } from '../../../lib/review-navigation.js';
import { summarizeReviewParts } from '../../../lib/review-report.js';
import type { PoolView } from '../../../lib/runtime-store';
import { semanticSegmentViews } from '../../../lib/semantic-state.js';
import { judgedReport, structureViews } from '../../../lib/structure-layer';
import type { PromoteResult, TermbaseDirection, TermbaseEntry, TermbaseKind } from '../../../lib/termbase';
import {
  describeTmSegmentAlignment, liveReferences, resolveActiveSegment,
  type TmActiveSegment, type TmSegmentAlignmentStatus,
} from '../../../lib/tm-segment';
import type { TmLexicalTermReference } from '../../../lib/tm-term-promote';
import type { TmDirection, TmEntry } from '../../../lib/translation-memory';
import type { UiLanguage } from '../../../lib/ui-language';
import { isLocalCore } from '../../../lib/ui-runtime';
import { shallowEqual, useSettledSlice, useWorkbenchSelector } from '../../../lib/use-workbench-selector';
import { reviewSelection, type WorkbenchController, type WorkbenchSnapshot } from '../../../lib/workbench-controller';
import type { Candidate, Draft, Finding, PairView, Span } from '../../../lib/workbench-model';
import {
  buildSegmentStatusRows,
  captureSegmentRowSnapshotStamp,
  isSegmentRowSnapshotCurrent,
  type SegmentRowSnapshotStamp,
  type SegmentStatusRow,
} from '../../../lib/workbench-segment-filter';
import { hasNonTypingReviewChange } from '../../../lib/workbench-selector';
import { isRunActive } from '../../../lib/workbench-store';
import {
  ConcordancePanel,
  type ConcordancePersisted,
  type ConcordanceRequestManager,
  type ConcordanceSeed,
} from '../concordance-panel';
import { KnowledgeLookup, type KnowledgeLookupPersisted, type KnowledgeLookupRequestManager } from '../knowledge-lookup';
import { MyMemory, type TmDictionaryStatusView, type TmPersistenceAdapter } from '../my-memory';
import { MyTerms, type MyTermsPersisted, type TermbaseDraftSeed, type TermbaseExternalFeedback } from '../my-terms';
import { QuickTermLookup, type TermSeed, type QuickTermLookupPersisted, type QuickTermLookupRequestManager } from '../quick-term-lookup';
import { ConsistencyLqaLayer, StructureLayer, SubtitleQaLayer, TargetedReviewLayer } from '../review-layers';
import { SemanticWorkbench, type ManualAttentionDetail } from '../semantic-workbench';
import { useUiLanguage } from '../ui-language-context';
import { ConsistencyPreview } from './consistency-preview';
import { EntityProfilesCard } from './entity-profiles-card';
import { SegmentFilterBar } from './segment-filter-bar';
import type { TmCursorStore } from './use-tm-workspace';
import { WorkspaceTermTrack } from './workspace-term-track';

export type ConsistencyScanState = null | (SegmentRowSnapshotStamp & {
  scanRetry: number;
  termbaseEntries: readonly TermbaseEntry[];
  lookupMatches: OfficialTermIndex['terms'];
} & ({ status: 'ready'; result: ConsistencyScanResult } | { status: 'error' }));

const EMPTY_CONSISTENCY: ConsistencyScanResult = { issues: [], inconsistencies: [], termbaseDrifts: [], scannedSegments: 0 };
const EMPTY_FINDINGS: Finding[] = [];
const EMPTY_RECONCILED: ReturnType<typeof reconcileChoices> = [];
const EMPTY_OFFICIAL: OfficialTermIndex = collectSessionOfficialTerms({});
const EMPTY_TM_SEGMENT: TmActiveSegment = {
  index: 0, total: 0, sourceText: '', targetText: '', prevSource: null, nextSource: null, targetRange: null, hasAlignedTarget: false,
};
const OK_ALIGNMENT: TmSegmentAlignmentStatus = { status: 'ok' };
const INSPECTOR_TABS = ['review', 'terms', 'memory'] as const;

export type SharedToolsProps = {
  doc: WorkbenchController;
  quick: boolean;
  effectiveTermbaseDirection: TermbaseDirection;
  localizedTermsOn: boolean;
  localizedTermsCandidatesOn: boolean;
  lookupPersisted: QuickTermLookupPersisted;
  onLookupPersistedChange: (next: QuickTermLookupPersisted) => void;
  lookupRequestManager: QuickTermLookupRequestManager;
  lookupMatches: OfficialTermIndex['terms'];
  onReturnToSelection?: () => void;
  onSeedLocalizedTermbase: (item: TermSeed) => void;
  knowledgeOn: boolean;
  knowledgePersisted: KnowledgeLookupPersisted;
  onKnowledgePersistedChange: Dispatch<SetStateAction<KnowledgeLookupPersisted>>;
  knowledgeRequestManager: KnowledgeLookupRequestManager;
  onInsertTerm: (text: string) => void;
  onMoveQueryToSource: (text: string) => void;
  termbaseEntries: TermbaseEntry[];
  onTermbaseEntriesChange: Dispatch<SetStateAction<TermbaseEntry[]>>;
  onTermbaseSavedBaseline?: (entries: readonly TermbaseEntry[]) => void;
  termbaseOpen: boolean;
  onTermbaseOpenChange: Dispatch<SetStateAction<boolean>>;
  termbaseDraftSeed: TermbaseDraftSeed | null;
  termbaseFeedback: TermbaseExternalFeedback | null;
  myTermsPersisted: MyTermsPersisted;
  onMyTermsPersistedChange: Dispatch<SetStateAction<MyTermsPersisted>>;
  tmCursorStore: TmCursorStore;
  hasBothTexts: boolean;
  reviewPairs?: () => void;
  currentTermsDbRevision: string | null;
  currentGameVersion: string | null;
  getDisplayTmBasis: () => { currentTermsDbRevision: string | null; currentGameVersion: string | null };
  getConfirmTmBasis: () => { currentTermsDbRevision: string | null; currentGameVersion: string | null };
  tmDictionaryStatus: TmDictionaryStatusView;
  selfHosted: boolean;
  tmStorageState: 'idle' | 'loading' | 'ready' | 'error';
  onRetryLoadTm?: () => void;
  tmPersistence?: TmPersistenceAdapter;
  tmEntries: TmEntry[];
  onTmEntriesChange: Dispatch<SetStateAction<TmEntry[]>>;
  onTmSavedBaseline?: (entries: readonly TmEntry[]) => void;
  onApplyMemorySuggestion: (index: number, text: string, expectedDraft: Draft) => boolean;
  onSelectTmSegment: (index: number) => void;
  tmOpen: boolean;
  onTmOpenChange: Dispatch<SetStateAction<boolean>>;
  concordanceOpen: boolean;
  onConcordanceOpenChange: Dispatch<SetStateAction<boolean>>;
  concordanceSeed: ConcordanceSeed | null;
  concordancePersisted: ConcordancePersisted;
  onConcordancePersistedChange: Dispatch<SetStateAction<ConcordancePersisted>>;
  concordanceRequestManager: ConcordanceRequestManager;
  onInsertConcordanceTarget: (text: string) => void;
  documentEpoch: number;
  getSnapshotStamp: () => SegmentRowSnapshotStamp;
  getTermPromoteContext: (direction: TmDirection, segmentIndex: number, sourceText: string, targetText: string) => {
    beforeTarget: string | null;
    promptReferences: readonly TmLexicalTermReference[];
  };
  onConfirmedTmSegment: (info: {
    segmentIndex: number;
    sourceText: string;
    targetText: string;
    entries: readonly TmEntry[];
    expectedStamp: SegmentRowSnapshotStamp;
  }) => void;
  autoPropagateOnConfirm: boolean;
  onAutoPropagateOnConfirmChange: (enabled: boolean) => void;
  onPromoteTerm: (candidate: {
    source: string;
    target: string;
    direction: TmDirection;
    kind: TermbaseKind;
    replaceSameSource?: boolean;
  }) => PromoteResult;
};

function LookupPanel({ quick, embedded, tools }: { quick: boolean; embedded?: boolean; tools: SharedToolsProps }) {
  return <QuickTermLookup
    quick={quick}
    embedded={embedded}
    localizedTermsOn={tools.localizedTermsOn}
    localizedTermsCandidatesOn={tools.localizedTermsCandidatesOn}
    persisted={tools.lookupPersisted}
    onPersistedChange={tools.onLookupPersistedChange}
    requestManager={tools.lookupRequestManager}
    onInsert={tools.onInsertTerm}
    onUseQuery={tools.onMoveQueryToSource}
    onSeedTermbase={tools.onSeedLocalizedTermbase}
  />;
}

function KnowledgePanel({ quick, embedded, tools }: { quick: boolean; embedded?: boolean; tools: SharedToolsProps }) {
  return <KnowledgeLookup
    enabled={tools.knowledgeOn}
    quick={quick}
    embedded={embedded}
    persisted={tools.knowledgePersisted}
    onPersistedChange={tools.onKnowledgePersistedChange}
    requestManager={tools.knowledgeRequestManager}
  />;
}

const TermsPanel = memo(function TermsPanel({ tools, active = true, onPreview }: {
  tools: SharedToolsProps;
  active?: boolean;
  onPreview?: (entry: TermbaseEntry) => void;
}) {
  const needsSource = active && tools.termbaseEntries.length > 0;
  const sourceDraft = useSettledSlice(tools.doc, s => s.draft, {
    active: needsSource,
    immediate: (p, n) => p.resetSignal !== n.resetSignal || p.documentEpoch !== n.documentEpoch,
    shouldDebounce: (p, n) => n.draft !== p.draft,
  });
  const officialSnap = useSettledSlice(tools.doc, s => s, {
    active,
    immediate: (p, n) => p.reports !== n.reports || p.semantic.long.records !== n.semantic.long.records
      || p.documentPromptReference !== n.documentPromptReference || p.segmentPromptReferences !== n.segmentPromptReferences,
    shouldDebounce: (p, n) => n.draft !== p.draft && (!!n.documentPromptReference || Object.keys(n.segmentPromptReferences).length > 0),
  });
  const knownOfficialTerms = useMemo(() => (active ? collectSessionOfficialTerms({
    reports: officialSnap.reports,
    longRecords: officialSnap.semantic.long.records,
    promptReferences: liveReferences(officialSnap.draft, officialSnap.documentPromptReference, officialSnap.segmentPromptReferences),
    lookupMatches: tools.lookupMatches,
  }) : EMPTY_OFFICIAL), [active, officialSnap, tools.lookupMatches]);
  return <MyTerms
    active={active}
    onPreview={onPreview}
    source={needsSource ? sourceDraft.source : ''}
    direction={tools.effectiveTermbaseDirection}
    entries={tools.termbaseEntries}
    setEntries={tools.onTermbaseEntriesChange}
    open={tools.termbaseOpen}
    onOpenChange={tools.onTermbaseOpenChange}
    draftSeed={tools.termbaseDraftSeed}
    externalFeedback={tools.termbaseFeedback}
    persisted={tools.myTermsPersisted}
    onPersistedChange={tools.onMyTermsPersistedChange}
    onSavedBaseline={tools.onTermbaseSavedBaseline}
    knownOfficialTerms={knownOfficialTerms}
    dictionaryRevision={tools.currentTermsDbRevision}
    getDisplayBasis={tools.getDisplayTmBasis}
  />;
});

const MemoryPanel = memo(function MemoryPanel({ tools, active = true, showPreview }: {
  tools: SharedToolsProps;
  active?: boolean;
  showPreview?: boolean;
}) {
  const { doc, tmCursorStore, onApplyMemorySuggestion } = tools;
  const extraSubscribe = useCallback(
    (schedule: (now: boolean) => void) => tmCursorStore.subscribe(() => {
      const cur = tmCursorStore.get();
      schedule(cur === null || cur.kind === 'index');
    }),
    [tmCursorStore],
  );
  const input = useSettledSlice(doc, s => ({ draft: s.draft, cursor: tmCursorStore.get() }), {
    active,
    isEqual: shallowEqual,
    immediate: (p, n) => p.resetSignal !== n.resetSignal,
    shouldDebounce: (p, n) => n.draft !== p.draft,
    extraSubscribe,
  });

  const activeTmSegment = useMemo(
    () => (active ? resolveActiveSegment(input.draft, input.cursor) : EMPTY_TM_SEGMENT),
    [active, input],
  );
  const tmAlignmentStatus = useMemo(
    () => (active ? describeTmSegmentAlignment(activeTmSegment) : OK_ALIGNMENT),
    [active, activeTmSegment],
  );
  const handleApplySuggestion = useCallback(
    (text: string) => tmCursorStore.get() === input.cursor && onApplyMemorySuggestion(activeTmSegment.index, text, input.draft),
    [tmCursorStore, input.cursor, input.draft, onApplyMemorySuggestion, activeTmSegment.index],
  );

  return <MyMemory
    active={active}
    showPreview={showPreview}
    sourceText={activeTmSegment.sourceText}
    targetText={activeTmSegment.targetText}
    prevSource={activeTmSegment.prevSource}
    nextSource={activeTmSegment.nextSource}
    segmentIndex={activeTmSegment.index}
    segmentTotal={activeTmSegment.total}
    alignmentStatus={tmAlignmentStatus}
    reviewPairs={tools.hasBothTexts ? tools.reviewPairs : undefined}
    direction={tools.effectiveTermbaseDirection}
    currentTermsDbRevision={tools.currentTermsDbRevision}
    currentGameVersion={tools.currentGameVersion}
    getDisplayBasis={tools.getDisplayTmBasis}
    getConfirmBasis={tools.getConfirmTmBasis}
    dictionaryStatus={tools.tmDictionaryStatus}
    storageMode={tools.selfHosted ? 'selfhost_sqlite' : 'public_memory'}
    storageState={tools.tmStorageState}
    onRetryLoad={tools.onRetryLoadTm}
    persistence={tools.tmPersistence}
    entries={tools.tmEntries}
    setEntries={tools.onTmEntriesChange}
    onSavedBaseline={tools.onTmSavedBaseline}
    onApplySuggestion={handleApplySuggestion}
    onSelectSegment={tools.onSelectTmSegment}
    open={tools.tmOpen}
    onOpenChange={tools.onTmOpenChange}
    termbaseEntries={tools.termbaseEntries}
    documentEpoch={tools.documentEpoch}
    getSnapshotStamp={tools.getSnapshotStamp}
    getTermPromoteContext={tools.getTermPromoteContext}
    onConfirmedSegment={tools.onConfirmedTmSegment}
    autoPropagateOnConfirm={tools.autoPropagateOnConfirm}
    onAutoPropagateOnConfirmChange={tools.onAutoPropagateOnConfirmChange}
    onPromoteTerm={tools.onPromoteTerm}
  />;
});

function ConcordanceSection({ embedded, tools }: { embedded?: boolean; tools: SharedToolsProps }) {
  return <ConcordancePanel
    entries={tools.tmEntries}
    preferredDirection={tools.effectiveTermbaseDirection}
    knowledgeOn={tools.knowledgeOn}
    embedded={embedded}
    open={tools.concordanceOpen}
    onOpenChange={tools.onConcordanceOpenChange}
    seed={tools.concordanceSeed}
    persisted={tools.concordancePersisted}
    onPersistedChange={tools.onConcordancePersistedChange}
    requestManager={tools.concordanceRequestManager}
    onInsertTarget={tools.onInsertConcordanceTarget}
  />;
}

export function WorkspaceQuickSide({ tools }: { tools: SharedToolsProps }) {
  const local = isLocalCore();
  const { lang } = useUiLanguage();
  const [more, setMore] = useState(false);
  // Typing a quick message does not open the personal libraries.
  const idle = !tools.termbaseEntries.length && !tools.tmEntries.length
    && !tools.termbaseOpen && !tools.tmOpen && !tools.concordanceOpen && tools.knowledgePersisted.state.kind === 'idle';
  return <div className="workspace-side">
    <LookupPanel quick tools={tools} />
    <details className="more-lookups" open={!idle || more} onToggle={event => { if (idle) setMore(event.currentTarget.open); }}>
      <summary hidden={!idle}>{msg(lang).workspace.moreLookups}</summary>
      <div className="more-lookups-body">
        {!local && <KnowledgePanel quick tools={tools} />}
        <TermsPanel tools={tools} />
        {local && <MemoryPanel tools={tools} showPreview />}
        {local && <KnowledgePanel quick tools={tools} />}
        <ConcordanceSection tools={tools} />
        {!local && <MemoryPanel tools={tools} />}
      </div>
    </details>
  </div>;
}

const selectPreviewSnapshot = (s: WorkbenchSnapshot) => s;

function ConsistencyPreviewBridge(props: Omit<ComponentProps<typeof ConsistencyPreview>, 'snapshot'>) {
  const liveSnapshot = useWorkbenchSelector(props.doc, selectPreviewSnapshot);
  return <ConsistencyPreview {...props} snapshot={liveSnapshot} />;
}

type InspectorProps = {
  lang: UiLanguage;
  doc: WorkbenchController;
  pool: PoolView;
  inspectorTab: 'review' | 'terms' | 'memory';
  /** Keep keyboard navigation and the chosen filter while hidden. */
  open: boolean;
  /** Set while closed: the review's own keys open the panel before moving. */
  onReveal?: () => void;
  onAttentionChange: (manualSplits: number, openPlaces: number, manualDetail?: ManualAttentionDetail) => void;
  onSelectTab: (tab: 'review' | 'terms' | 'memory') => void;
  reviewBadgeCount: number;
  validInput: boolean;
  reviewsClosed: boolean;
  consistencyState: ConsistencyScanState;
  scanRetry: number;
  retryScan: () => void;
  onJumpTo: (side: 'source' | 'target', span: Span) => void;
  onOpenRevision: (finding: Finding, candidate: Candidate, trigger: HTMLButtonElement) => void;
  onPromoteToTermbase: (item: { source: string; target: string; direction?: TermbaseDirection }) => void;
  onActiveSemanticChange: (id: string | null) => void;
  tmBatchBusy: boolean;
  onTranslateSegment: (view: PairView) => void;
  onConfirmSegment: (
    row: SegmentStatusRow,
    stamp: SegmentRowSnapshotStamp,
  ) => Promise<{ ok: true; status: 'added' | 'updated' } | { ok: false; error: string }>;
  onBatchConfirmSegments: (
    rows: readonly SegmentStatusRow[],
    stamp: SegmentRowSnapshotStamp,
  ) => Promise<{
    confirmedCount: number;
    stoppedError: 'list_full' | 'list_too_large' | 'storage_error' | 'stale_snapshot' | null;
  }>;
  tools: SharedToolsProps;
};

const InspectorReviewPanel = memo(function InspectorReviewPanel({
  lang,
  doc,
  pool,
  hidden,
  active,
  flushRef,
  preview,
  onOpenPreview,
  onClosePreview,
  onReveal,
  onAttentionChange,
  validInput,
  reviewsClosed,
  consistencyState,
  scanRetry,
  retryScan,
  onJumpTo,
  onOpenRevision,
  onPromoteToTermbase,
  onActiveSemanticChange,
  tmBatchBusy,
  onTranslateSegment,
  onConfirmSegment,
  onBatchConfirmSegments,
  tools,
}: Omit<InspectorProps, 'inspectorTab' | 'open' | 'onSelectTab' | 'reviewBadgeCount'> & {
  hidden: boolean;
  active: boolean;
  flushRef: MutableRefObject<() => void>;
  preview: { request: ConsistencyPropagationRequest; key: number } | null;
  onOpenPreview: (request: ConsistencyPropagationRequest) => void;
  onClosePreview: () => void;
}) {
  const m = msg(lang);
  const snapshot = useSettledSlice(doc, s => s, {
    delay: active ? 200 : 250,
    deps: [active],
    flushRef,
    immediate: hasNonTypingReviewChange,
    shouldDebounce: (p, n) => n.draft !== p.draft && (active || n.semantic.placed.length > 0 || hasTargetText(n.draft)),
  });
  const { draft, choices, imported, reports, phase, translating, documentEpoch, sourceRevision, targetRevision } = snapshot;
  const segmentRowStamp = useMemo<SegmentRowSnapshotStamp>(
    () => captureSegmentRowSnapshotStamp({ documentEpoch, sourceRevision, targetRevision, draft }),
    [documentEpoch, sourceRevision, targetRevision, draft],
  );
  const latest = reports.at(-1) ?? null;
  const previous = reports.at(-2) ?? null;
  const [verdictFilter, setVerdictFilter] = useState<(typeof FILTERS)[number]['id']>('actionable');
  const [canonicalFindingId, setCanonicalFindingId] = useState<string | null>(null);
  const verdictFilterRef = useRef(verdictFilter);
  useEffect(() => { verdictFilterRef.current = verdictFilter; }, [verdictFilter]);
  useEffect(() => doc.subscribeSelector(
    s => s.reports.at(-1) ?? null,
    nextLatest => {
      const nextJudged = nextLatest ? judgedReport(nextLatest.report) : null;
      const allFindings = nextJudged?.report.findings ?? EMPTY_FINDINGS;
      const nextVisible = nextJudged ? filterFindings(allFindings, verdictFilterRef.current) : EMPTY_FINDINGS;
      setCanonicalFindingId(prev => {
        const nextActive = reconcileActiveId(prev, nextVisible);
        if (nextActive !== null) return nextActive;
        return prev !== null && allFindings.some(f => f.id === prev) ? prev : null;
      });
    },
  ), [doc]);
  useLayoutEffect(() => {
    if (latest) document.getElementById('inspector-panel-review')?.scrollTo(0, 0);
  }, [latest]);

  const judged = useMemo(() => (latest ? judgedReport(latest.report) : null), [latest]);
  const visibleFindings = useMemo(
    () => (judged ? filterFindings(judged.report.findings, verdictFilter) : EMPTY_FINDINGS),
    [judged, verdictFilter],
  );
  const findingCounts = useMemo(
    () => findingVerdictCounts(judged?.report.findings ?? EMPTY_FINDINGS),
    [judged],
  );
  const activeFindingId = reconcileActiveId(canonicalFindingId, visibleFindings);
  const activeVisibleIndex = visibleFindings.findIndex(finding => finding.id === activeFindingId);
  const handleVerdictFilterChange = useCallback((nextFilter: (typeof FILTERS)[number]['id']) => {
    setVerdictFilter(nextFilter);
    setCanonicalFindingId(prev => {
      const nextVisible = judged ? filterFindings(judged.report.findings, nextFilter) : EMPTY_FINDINGS;
      const nextActive = reconcileActiveId(prev, nextVisible);
      return nextActive !== null ? nextActive : prev;
    });
  }, [judged]);
  const selectFinding = useCallback((id: string) => {
    setCanonicalFindingId(id);
    const panel = document.getElementById('inspector-panel-review');
    const row = panel?.querySelector(`[data-mention-id="${CSS.escape(id)}"]`);
    if (!panel || !row) return;
    if (panel.scrollHeight <= panel.clientHeight) {
      row.scrollIntoView({ block: 'nearest', inline: 'nearest' });
      return;
    }
    const bounds = panel.getBoundingClientRect();
    const item = row.getBoundingClientRect();
    if (item.top < bounds.top + 16 || item.bottom > bounds.bottom - 16) {
      panel.scrollBy(0, item.top - bounds.top - 16);
    }
  }, []);

  const { reconciled, ready, current } = useMemo(
    () => (latest || choices.length ? reviewSelection({ draft, choices, reports, imported, phase })
      : { reconciled: EMPTY_RECONCILED, ready: [], current: false }),
    [draft, choices, reports, latest, imported, phase],
  );
  const summaryParts = useMemo(() => (judged ? summarizeReviewParts(judged.report) : null), [judged]);
  const comparison = useMemo(() => (latest && previous ? compareReports(previous, latest) : null), [previous, latest]);
  const direction = directionOf(draft);
  const sourceLength = sourceChars(draft);
  const targetLength = targetChars(draft);
  const sourceCompatible = !!latest?.trusted && latest.direction === direction && latest.source === draft.source;

  const hasConsistencyContent = hasSourceContent(draft) && hasTargetContent(draft);
  const consistencyMatches = consistencyState !== null
    && hasConsistencyContent
    && isSegmentRowSnapshotCurrent(segmentRowStamp, consistencyState)
    && consistencyState.scanRetry === scanRetry
    && consistencyState.termbaseEntries === tools.termbaseEntries
    && consistencyState.lookupMatches === tools.lookupMatches;
  const scanReady = consistencyMatches && consistencyState.status === 'ready';
  const consistencyScanError = consistencyMatches && consistencyState.status === 'error';
  const consistencyScan = useMemo(
    () => (scanReady ? consistencyState.result : EMPTY_CONSISTENCY),
    [scanReady, consistencyState],
  );
  const knownOfficialTerms = useMemo(() => {
    if (!active) return EMPTY_OFFICIAL;
    return collectSessionOfficialTerms({
      reports,
      longRecords: snapshot.semantic.long.records,
      promptReferences: liveReferences(draft, snapshot.documentPromptReference, snapshot.segmentPromptReferences),
      lookupMatches: tools.lookupMatches,
    });
  }, [active, draft, reports, snapshot.semantic.long.records, snapshot.documentPromptReference, snapshot.segmentPromptReferences, tools.lookupMatches]);

  const subscribeTmCursor = useCallback(
    (cb: () => void) => (active ? tools.tmCursorStore.subscribe(cb) : () => {}),
    [active, tools.tmCursorStore],
  );
  const tmCursor = useSyncExternalStore(
    subscribeTmCursor,
    () => (active ? tools.tmCursorStore.get() : null),
    () => null,
  );

  const activeSegmentIndex = useMemo(() => {
    if (!active) return 0;
    if (tmCursor === null) return 0;
    if (tmCursor.kind === 'index') return tmCursor.index;
    return resolveActiveSegment(draft, tmCursor).index;
  }, [active, draft, tmCursor]);

  const segmentStatusRows = useMemo(() => {
    if (!active) return [];
    const { semantic, basis, structure, capabilities, run } = snapshot;
    const pairViews = isLong(draft) || semantic.results.length || semantic.placed.length
      ? semanticSegmentViews(draft, semantic, basis, sessionReviewFeatures(capabilities)).items as PairView[] : [];
    return buildSegmentStatusRows({
      draft, layer1: structureViews(draft, structure), consistencyScan, latestReport: latest,
      semantic, pairViews, tmEntries: tools.tmEntries, pendingSource: doc.pendingTranslateSources(run),
    });
  }, [active, snapshot, draft, consistencyScan, latest, tools.tmEntries, doc]);

  const termTrack = useCallback((longTerms: ReactNode): ReactNode => <WorkspaceTermTrack
    lang={lang} doc={doc} latest={latest} judged={judged} summaryParts={summaryParts} comparison={comparison}
    current={current} source={draft.source} target={draft.target}
    direction={direction}
    sourceLength={sourceLength} targetLength={targetLength}
    sourceCompatible={sourceCompatible} phase={phase} verdictFilter={verdictFilter} onVerdictFilterChange={handleVerdictFilterChange}
    visibleFindings={visibleFindings} findingCounts={findingCounts} activeFindingId={activeFindingId}
    activeVisibleIndex={activeVisibleIndex} onSelectFinding={selectFinding} onJumpTo={onJumpTo}
    onOpenRevision={onOpenRevision} termbaseEntries={tools.termbaseEntries}
    onPromoteToTermbase={onPromoteToTermbase} longTerms={longTerms}
    checkDisabled={!validInput || phase === 'loading' || translating || reviewsClosed}
    onCheck={withChoices => void doc.check(withChoices, { reviewsClosed })}
  />, [
    lang, doc, latest, judged, summaryParts, comparison, current,
    draft, direction, sourceLength, targetLength, sourceCompatible, phase,
    verdictFilter, handleVerdictFilterChange, visibleFindings, findingCounts, activeFindingId, activeVisibleIndex,
    selectFinding, onJumpTo, onOpenRevision, tools.termbaseEntries, onPromoteToTermbase,
    validInput, translating, reviewsClosed,
  ]);

  const reasonText = (item: { reason: string; code?: string }) =>
    ((m.choiceReasons as Record<string, string>)[item.code ?? ''] ?? item.reason);

  return <div
    id="inspector-panel-review"
    role="tabpanel"
    aria-labelledby="inspector-tab-review"
    className="inspector-panel"
    hidden={hidden}
  >
    {preview && <ConsistencyPreviewBridge key={preview.key} doc={doc} lang={lang}
      request={preview.request} official={knownOfficialTerms} scan={scanReady ? consistencyScan : null}
      scanError={consistencyScanError} entries={tools.termbaseEntries}
      reviewDisabled={snapshot.inFlight || snapshot.translating || isRunActive(snapshot.run, snapshot.pairTranslating)
        || (pool.kind === 'success' && pool.data.reviews.remaining === 0)}
      pending={[tools.lookupPersisted.terms, tools.lookupPersisted.localizedTerms].some(state => state?.kind === 'loading')}
      onClose={onClosePreview} onRetry={() => { retryScan(); onOpenPreview(preview.request); }} />}
    {choices.length > 0 && <div className="choice-records"><h3>{fill(m.review.choiceHeader, { ready: ready.length, pending: choices.length - ready.length })}</h3>
      {choices.map((choice, i) => {
        const rec = reconciled[i];
        if (!rec) return null;
        const canConfirm = rec.status === 'pending' && rec.code !== 'duplicate_position' && doc.canConfirmChoice(i);
        return <div className="choice-record" key={i}><p>{choice.candidate ? fill(m.review.choicePair, { span: choice.source_span.text, zh: choice.candidate.zh, en: choice.candidate.en }) : fill(m.review.choiceNotTerm, { span: choice.source_span.text })} — {rec.status === 'applicable' ? m.review.choiceApplicable : m.review.choicePending}</p><p>{reasonText(rec)}</p><div className="finding-actions">{canConfirm && <button type="button" className="text-button" disabled={phase === 'loading'} onClick={() => doc.confirmChoice(i)}>{m.review.choiceConfirm}</button>}<button type="button" className="text-button" onClick={() => doc.removeChoice(i)}>{m.review.choiceRemove}</button></div></div>;
      })}
    </div>}
    <SubtitleQaLayer
      doc={doc}
      snapshot={snapshot}
      lang={lang}
      locate={onJumpTo}
      segmentStatusRows={segmentStatusRows}
    />
    <SemanticWorkbench
      doc={doc}
      snapshot={snapshot}
      lang={lang}
      pool={pool}
      locate={onJumpTo}
      termTrack={termTrack}
      layers={<>
        <StructureLayer doc={doc} snapshot={snapshot} lang={lang} locate={onJumpTo} active={active} />
        <ConsistencyLqaLayer key={snapshot.documentEpoch} lang={lang} locate={onJumpTo}
          draft={snapshot.draft} official={knownOfficialTerms} scan={consistencyScan}
          scanError={consistencyScanError} onPreview={onOpenPreview} active={active} />
        <TargetedReviewLayer doc={doc} snapshot={snapshot} lang={lang} pool={pool} locate={onJumpTo} active={active} />
      </>}
      segmentFilter={(
        <SegmentFilterBar
          lang={lang}
          rows={segmentStatusRows}
          snapshotStamp={segmentRowStamp}
          stale={segmentRowStamp.draft !== doc.getSnapshot().draft}
          activeSegmentIndex={activeSegmentIndex}
          resetSignal={snapshot.resetSignal}
          tmBusy={tmBatchBusy}
          tmStorageUnavailable={tools.selfHosted && tools.tmStorageState !== 'ready'}
          onJumpTo={onJumpTo}
          onSelectSegment={tools.onSelectTmSegment}
          onConfirmSegment={onConfirmSegment}
          onBatchConfirm={onBatchConfirmSegments}
        />
      )}
      onTranslateSegment={onTranslateSegment}
      onReveal={onReveal}
      onAttentionChange={onAttentionChange}
      termbaseEntries={tools.termbaseEntries}
      onPromoteToTermbase={onPromoteToTermbase}
      onActiveSemanticChange={onActiveSemanticChange}
      active={active}
    />
  </div>;
});

const selectTermsPanelSlice = (s: WorkbenchSnapshot) => ({
  entityProfiles: s.entityProfiles,
  resetSignal: s.resetSignal,
});

const InspectorTermsPanel = memo(function InspectorTermsPanel({
  lang,
  doc,
  hidden,
  active,
  tools,
  onOpenPreview,
}: {
  lang: UiLanguage;
  doc: WorkbenchController;
  hidden: boolean;
  active: boolean;
  tools: SharedToolsProps;
  onOpenPreview: (request: ConsistencyPropagationRequest) => void;
}) {
  const m = msg(lang);
  const { entityProfiles, resetSignal } = useWorkbenchSelector(doc, selectTermsPanelSlice, shallowEqual);
  const handlePreview = useCallback((entry: TermbaseEntry) => onOpenPreview({
    kind: 'termbase_drift', entryId: entry.id, source: entry.source, rawTarget: entry.target,
    expectedTarget: entry.kind === 'do_not_translate' ? entry.source : entry.target, entryKind: entry.kind,
  }), [onOpenPreview]);
  return <div
    id="inspector-panel-terms"
    role="tabpanel"
    aria-labelledby="inspector-tab-terms"
    className="inspector-panel inspector-stack"
    hidden={hidden}
  >
    {tools.onReturnToSelection && <button className="text-button" type="button" onClick={tools.onReturnToSelection}>{m.consistency.back}</button>}
    <LookupPanel quick={false} embedded tools={tools} />
    <KnowledgePanel quick={false} embedded tools={tools} />
    <TermsPanel tools={tools} active={active} onPreview={handlePreview} />
    <EntityProfilesCard
      lang={lang}
      profiles={entityProfiles}
      resetSignal={resetSignal}
      onUpsert={(input, editingIndex) => doc.upsertEntityProfile(input, editingIndex)}
      onRemove={index => doc.removeEntityProfile(index)}
      onClear={() => doc.clearEntityProfiles()}
    />
  </div>;
});

const InspectorMemoryPanel = memo(function InspectorMemoryPanel({
  hidden,
  active,
  tools,
}: {
  hidden: boolean;
  active: boolean;
  tools: SharedToolsProps;
}) {
  return <div
    id="inspector-panel-memory"
    role="tabpanel"
    aria-labelledby="inspector-tab-memory"
    className="inspector-panel inspector-stack"
    hidden={hidden}
  >
    <ConcordanceSection embedded tools={tools} />
    <MemoryPanel tools={tools} active={active} />
  </div>;
});

const selectEntityProfileCount = (s: WorkbenchSnapshot) => s.entityProfiles.length;

export const WorkspaceInspector = memo(function WorkspaceInspector({
  inspectorTab,
  open,
  onSelectTab,
  reviewBadgeCount,
  ...rest
}: InspectorProps) {
  const { lang, doc, tools } = rest;
  const m = msg(lang);
  const w = m.workspace;
  const entityProfileCount = useWorkbenchSelector(doc, selectEntityProfileCount);
  const [preview, setPreview] = useState<{ request: ConsistencyPropagationRequest; key: number } | null>(null);
  const flushReviewRef = useRef<() => void>(() => {});
  const tabRefs = useRef<Record<'review' | 'terms' | 'memory', HTMLButtonElement | null>>({
    review: null,
    terms: null,
    memory: null,
  });
  const openPreview = useCallback((request: ConsistencyPropagationRequest) => {
    setPreview(prev => ({ request, key: (prev?.key ?? 0) + 1 }));
    onSelectTab('review');
  }, [onSelectTab]);
  const closePreview = useCallback(() => setPreview(null), []);
  function handleTabKeyDown(event: KeyboardEvent<HTMLDivElement>) {
    const idx = INSPECTOR_TABS.indexOf(inspectorTab);
    let nextTab: 'review' | 'terms' | 'memory' | null = null;
    if (event.key === 'ArrowRight') nextTab = INSPECTOR_TABS[(idx + 1) % INSPECTOR_TABS.length]!;
    else if (event.key === 'ArrowLeft') nextTab = INSPECTOR_TABS[(idx - 1 + INSPECTOR_TABS.length) % INSPECTOR_TABS.length]!;
    else if (event.key === 'Home') nextTab = INSPECTOR_TABS[0];
    else if (event.key === 'End') nextTab = INSPECTOR_TABS[INSPECTOR_TABS.length - 1]!;
    if (!nextTab) return;
    event.preventDefault();
    onSelectTab(nextTab);
    tabRefs.current[nextTab]?.focus();
  }
  const flushIfOpen = useCallback(() => {
    if (open && inspectorTab === 'review') flushReviewRef.current();
  }, [open, inspectorTab]);

  return <aside
    id="workspace-inspector"
    className="manuscript-review-pane workspace-inspector"
    aria-label={w.inspectorAria}
    hidden={!open}
    onPointerEnter={flushIfOpen}
    onFocusCapture={flushIfOpen}
  >
    <button type="button" className="text-button inspector-back" onClick={() => {
      document.getElementById('review-target')?.scrollIntoView({ block: 'center' });
      // Focus goes to the check button, not the editor, which would raise a phone keyboard over the translation.
      document.querySelector<HTMLElement>('[data-testid="review-toggle"]')?.focus({ preventScroll: true });
    }}>{w.backToTranslation}</button>
    <div className="inspector-tabs" role="tablist" aria-label={w.inspectorAria} data-testid="inspector-tabs" onKeyDown={handleTabKeyDown}>
      <button
        ref={el => { tabRefs.current.review = el; }}
        type="button"
        role="tab"
        id="inspector-tab-review"
        tabIndex={inspectorTab === 'review' ? 0 : -1}
        aria-selected={inspectorTab === 'review'}
        aria-controls="inspector-panel-review"
        data-inspector-tab="review"
        onClick={() => onSelectTab('review')}
      >
        <span>{w.inspectorReview}</span>
        {reviewBadgeCount > 0 && <span className="inspector-badge">{reviewBadgeCount}</span>}
      </button>
      <button
        ref={el => { tabRefs.current.terms = el; }}
        type="button"
        role="tab"
        id="inspector-tab-terms"
        tabIndex={inspectorTab === 'terms' ? 0 : -1}
        aria-selected={inspectorTab === 'terms'}
        aria-controls="inspector-panel-terms"
        data-inspector-tab="terms"
        onClick={() => onSelectTab('terms')}
      >
        <span>{w.inspectorTerms}</span>
        {(tools.termbaseEntries.length + entityProfileCount) > 0 && (
          <span className="inspector-badge">{tools.termbaseEntries.length + entityProfileCount}</span>
        )}
      </button>
      <button
        ref={el => { tabRefs.current.memory = el; }}
        type="button"
        role="tab"
        id="inspector-tab-memory"
        tabIndex={inspectorTab === 'memory' ? 0 : -1}
        aria-selected={inspectorTab === 'memory'}
        aria-controls="inspector-panel-memory"
        data-inspector-tab="memory"
        onClick={() => onSelectTab('memory')}
      >
        <span>{w.inspectorMemory}</span>
        {tools.tmEntries.length > 0 && <span className="inspector-badge">{tools.tmEntries.length}</span>}
      </button>
    </div>
    <InspectorReviewPanel
      {...rest}
      hidden={inspectorTab !== 'review'}
      active={open && inspectorTab === 'review'}
      flushRef={flushReviewRef}
      preview={preview}
      onOpenPreview={openPreview}
      onClosePreview={closePreview}
    />
    <InspectorTermsPanel
      lang={lang}
      doc={doc}
      hidden={inspectorTab !== 'terms'}
      active={open && inspectorTab === 'terms'}
      tools={tools}
      onOpenPreview={openPreview}
    />
    <InspectorMemoryPanel
      hidden={inspectorTab !== 'memory'}
      active={open && inspectorTab === 'memory'}
      tools={tools}
    />
  </aside>;
});

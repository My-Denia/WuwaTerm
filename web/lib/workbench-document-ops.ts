// Document-level editing, choices, undo/redo, target revision, and single-request
// check/translate operations for WorkbenchController. Zero React imports.
import { DOCUMENT_CONTENT } from './document-wire.js';
import { offsets, scalarLength, type TypedChanges } from './text-offsets.js';
import {
  REPORT_V4,
  REPORT_V5,
  REVIEW_FEATURE_AMBIGUOUS_MENTION,
  makeChoice,
  mentionId,
  recoverSpan,
  validReport,
  validSpan,
} from './manuscript.js';
import { CAPABILITY_PROMPT_REFERENCES } from './knowledge-query.js';
import { applySelectedReplacements } from './content-intent.ts';
import { refsFrom } from './document-plan.ts';
import { markSessionMutated, openSession, query, replayText, groupWrites, type Splice, type ManuscriptSessionHandle, type ManuscriptStep, type PairAction } from './ownership.ts';
import {
  hasSourceContent, hasSourceText, hasTargetContent, hasTargetText,
  project, projection, readLiveText, summary, releaseSession, shareProjection, legacyProtection, noteReplaced, type TextChange,
} from './draft-ownership.ts';
import { draftSlot, translateDocument } from './document-stream.ts';
import { captureChoiceBases, reviewOrigins, restoreCheckedWindows, isLong, reviewAlignments } from './long-review.ts';
import { highlightSegments, revisionOf } from './review-report.js';
import { currentResults, emptySemantic, longHoldsWork, mapSemanticEdit } from './semantic-state.js';
import { reconfigureCsvColumns } from './structured-formats.ts';
import { formatEnvelopeOf, protectedParagraphs } from './workbench-protection.ts';
import { spliceOccurrence } from './target-revision.js';
import { adopt, memorySlots, receiptAt } from './tm-segment.ts';
import { documentBlocker, documentBody } from './workbench-tm-translate.ts';
import { diffSplice } from './semantic-run.js';
import { scalarOffset } from './workbench-model.ts';
import type {
  Candidate, Draft, DraftEditSplices, ErrorState, Finding, LineEnding, NoticeState, PendingStructuredImport, PendingWorkfile,
  PromptReferenceRecord, Report, SemanticState, Snapshot, Span,
  StructuredColumnChangeOutcome, TargetRevisionCommand, TargetRevisionResult,
} from './workbench-model.ts';
import {
  EMPTY_DRAFT,
  MAX_CHOICES,
  TYPING_COALESCE_MS,
  detectEol,
  detailOf,
  emptyPromptReferencesData,
  errorFrom,
  failureFields,
  isRunActive,
  nextDraftRevisions,
  promptReferencesOn,
  resolvePromptReferences,
  reviewSelection, rememberSave,
  toLf,
  workPresent,
  type ActiveTranslationStream,
  type PendingCompletedTranslation,
  type TranslationStreamState,
  type TimelineStep, type MetaDelta, type Replacement, type SavedManuscript,
  type WorkbenchHost,
  type WorkbenchSnapshot,
} from './workbench-store.ts';
import { REVIEW_REQUEST_LIMIT, thrownCode } from './workbench-transport.ts';
import { directionOf, editDirection } from './direction.js';

function abortActiveStream(host: WorkbenchHost): void {
  if (host.rt.activeStream) {
    host.rt.activeStream.abort.abort();
    host.rt.activeStream = null;
  }
}

/** A new text in manuscript review starts without a pick; quick translation's choice stays, its select shows it. */
function keptPick(state: Pick<WorkbenchSnapshot, 'workspaceMode' | 'draft'>): Draft['direction'] {
  return state.workspaceMode === 'quick' ? state.draft.direction : null;
}

function checkedBeforePairing({ draft, semantic }: WorkbenchSnapshot) {
  if (!semantic.results.length) return;
  reviewOrigins(draft);
  return currentResults(draft, semantic.results);
}

function hasReview(s: SemanticState) {
  return s.results.length || s.placed.length || s.decisions.length || s.texts.length || s.history.length
    || s.long.records.length || s.long.history.length;
}

export function priorFields(state: WorkbenchSnapshot, next?: Draft, semantic = false): MetaDelta {
  const { draft, quickReply } = state;
  return {
    ...(semantic || (next && hasReview(state.semantic)) ? { semantic: state.semantic } : {}),
    ...(next && draft.direction !== next.direction ? { direction: draft.direction } : {}),
    ...(next && draft.alignments !== next.alignments ? { alignments: draft.alignments } : {}),
    ...(next ? { quickReply } : {}),
    ...(next && summary(draft)?.restoredProtection !== summary(next)?.restoredProtection
      ? { protection: !!summary(draft)?.restoredProtection } : {}),
  };
}

function rangesOf(edits: readonly Splice[]) {
  return edits.map(({ start, end, text }) => ({
    start: scalarOffset(start), oldEnd: scalarOffset(end), newEnd: scalarOffset(start + scalarLength(text)),
  })).reverse();
}

// Writers supply simultaneous ranges. Native batches run right to left so
// coordinates for the remaining edits always refer to the original text.
export function replacements(before: Draft, next: Draft, ranges?: DraftEditSplices) {
  const edits: Splice[] = [];
  for (const side of ['source', 'target'] as const) {
    const text = next[side];
    if (text === before[side] && !ranges?.[side]?.length) continue;
    const index = offsets(text);
    const changed = ranges?.[side] ?? [diffSplice(before[side], text)];
    let shift = 0;
    for (const change of changed) {
      if (!change) continue;
      const { start, oldEnd, newEnd } = change;
      edits.push({ side, start, end: oldEnd, text: text.slice(index.unit(start + shift), index.unit(newEnd + shift)), inferred: !ranges?.[side] });
      shift += newEnd - oldEnd;
    }
  }
  return edits.reverse();
}

function mapEditsToUtf16(session: ManuscriptSessionHandle, edits: readonly Splice[]) {
  const out = new Array<{ side: 'source' | 'target'; from_u16: number; to_u16: number; text: string }>(edits.length);
  for (const side of ['source', 'target'] as const) {
    const idx: number[] = [];
    const coords: number[] = [];
    for (let i = 0; i < edits.length; i += 1) {
      const e = edits[i]!;
      if (e.side === side) { idx.push(i); coords.push(e.start, e.end); }
    }
    if (!idx.length) continue;
    const mapped = session.mapCoords(side, 'scalar_to_utf16', coords);
    for (let j = 0; j < idx.length; j += 1) {
      const i = idx[j]!;
      out[i] = { side, from_u16: mapped[j * 2]!, to_u16: mapped[j * 2 + 1]!, text: edits[i]!.text };
    }
  }
  return out;
}

export function writeDraft(host: WorkbenchHost, next: Draft, ranges?: DraftEditSplices) {
  const before = host.getState().draft;
  const edits = replacements(before, next, ranges);
  if (edits.length) {
    const utf16 = mapEditsToUtf16(host.session, edits);
    groupWrites(host.session);
    const step = host.session.editBatch(edits);
    if (!step.utf16_splices?.length) step.utf16_splices = utf16;
    project(next, host.session, step, projection(before).restoredProtection);
  } else shareProjection(before, next);
  const splices = {
    source: rangesOf(edits.filter(e => e.side === 'source')),
    target: rangesOf(edits.filter(e => e.side === 'target')),
  };
  return { edits, splices };
}

export function editDraft(host: WorkbenchHost, next: Draft, message: NoticeState = '', pairing?: PairAction,
  checked?: ReturnType<typeof currentResults>): void {
  const state = host.getState();
  const before = state.draft;
  host.endTyping();
  if (!pairing && next.source === before.source && next.target === before.target) checked = checkedBeforePairing(state);
  const replacing = !pairing && (next.alignments?.length && next.alignments !== before.alignments
    || (summary(next) && summary(next)?.session !== host.session));
  if (!pairing && !replacing) writeDraft(host, next);
  const nextSemantic = mapSemanticEdit(state.semantic, before, next, undefined, pairing, checked) as SemanticState;
  const { history } = replacing ? host.pushDocumentUndo()
    : host.pushUndo(priorFields(state, next), summary(before)?.info !== summary(next)?.info);
  abortActiveStream(host);
  host.rt.docAbort?.abort();
  host.rt.docAbort = null;
  host.rt.docGeneration += 1;
  host.setState({
    history, phase: 'idle', translating: false, translationStream: null, error: null,
    generation: host.rt.docGeneration, inFlight: false, draft: next, semantic: nextSemantic,
    notice: message, contextTrimmed: false, tmReceipt: null,
  });
}

// CM changes use the original UTF-16 coordinates, so apply them right to left.
// The textarea still submits an independent value and can deliver stale ranges.
function applyRanges(text: string, ranges: TypedChanges['ranges']) {
  for (let i = ranges.length - 1; i >= 0; i--) {
    const { from, to, insert } = ranges[i];
    text = text.slice(0, from) + insert + text.slice(to);
  }
  return text;
}

const MAX_LAZY_DEPTH = 128;
type LazyCell = { value?: string; resolve: (() => string) | null; depth: number; owner: Draft };
const lazyCells = new WeakMap<Draft, Partial<Record<'source' | 'target', LazyCell>>>();

function attachLazyCell(draft: Draft, side: 'source' | 'target', cell: LazyCell) {
  let slot = lazyCells.get(draft);
  if (!slot) { slot = {}; lazyCells.set(draft, slot); }
  slot[side] = cell;
  const seal = (value: string) => {
    Object.defineProperty(draft, side, { value, writable: true, enumerable: true, configurable: true });
    return value;
  };
  Object.defineProperty(draft, side, {
    enumerable: true, configurable: true,
    get: () => {
      if (cell.value === undefined) {
        const live = cell.depth >= 4 ? (readLiveText(draft, side) ?? readLiveText(cell.owner, side)) : null;
        cell.value = live ?? cell.resolve!();
        cell.resolve = null;
        cell.depth = 0;
      }
      return seal(cell.value);
    },
    set: seal,
  });
}

function copySide(from: Draft, to: Draft, side: 'source' | 'target') {
  const desc = Object.getOwnPropertyDescriptor(from, side);
  if (desc && 'value' in desc) { to[side] = desc.value; return; }
  const cell = lazyCells.get(from)?.[side];
  if (cell?.value !== undefined) { to[side] = cell.value; return; }
  if (cell) attachLazyCell(to, side, cell);
  else to[side] = from[side];
}

export function editText(
  host: WorkbenchHost, side: 'source' | 'target', rawValue: string | Omit<TypedChanges, 'base'>,
  options: { composing?: boolean; coalesce?: boolean; eol?: LineEnding; typed?: TypedChanges; changes?: readonly TextChange[] } = {},
): void {
  const state = host.getState();
  const { draft: before } = state;
  const direct = typeof rawValue !== 'string';
  const composing = !!options.composing;
  const ime = host.rt.composingSide === side;
  const session = host.session;
  const fastDirect = direct && !ime;
  let value = '';
  let typed: TypedChanges | undefined;
  let unchangedText = false;
  if (fastDirect) {
    const { ranges, pasted } = rawValue;
    if (!ranges.length) return;
    if (ranges.every(r => r.to - r.from === r.insert.length)) {
      const isBmp = session.isBmp(side);
      unchangedText = ranges.every(r => r.from === r.to
        || session.readSlice(side, isBmp ? r.from : session.utf16ToScalar(side, r.from), isBmp ? r.to : session.utf16ToScalar(side, r.to)) === r.insert);
    }
    if (unchangedText && !(pasted && ranges.some(r => r.to > r.from))) return;
  } else {
    value = direct ? applyRanges(before[side], rawValue.ranges) : toLf(rawValue);
    typed = direct ? { ...rawValue, base: before[side] } : rawValue === value ? options.typed : undefined;
    unchangedText = value === before[side];
    if (unchangedText && !(typed?.pasted && typed.base === value && typed.ranges.some(r => r.to > r.from))) {
      if (ime && !composing) host.endTyping();
      return;
    }
  }
  const prevCell = fastDirect ? lazyCells.get(before)?.[side] : undefined;
  const nextDepth = fastDirect ? (prevCell && prevCell.value === undefined ? prevCell.depth + 1 : 1) : 0;
  let next: Draft;
  if (fastDirect) {
    next = {} as Draft;
    for (const s of ['source', 'target'] as const) {
      if (s === side && !unchangedText) {
        attachLazyCell(next, s, { resolve: () => applyRanges(before[s], rawValue.ranges), depth: nextDepth, owner: next });
      } else copySide(before, next, s);
    }
    next.direction = before.direction;
    next.alignments = null;
  } else {
    next = { ...before, [side]: value, alignments: null };
  }
  const top = state.history.at(-1);
  let from = before;
  let semantic = state.semantic;
  let edits: Splice[] | undefined;
  if (ime && top?.kind === 'session') {
    // Intermediate candidates can unlink a paragraph. Native undo restores
    // its identity before applying the next candidate at the same occurrence.
    markSessionMutated(session);
    const restored = session.undo();
    const { direction = before.direction, alignments = before.alignments, quickReply } = top.patch;
    from = { ...before, direction, alignments };
    from[side] = replayText(before[side], side, restored);
    project(from, session, restored, projection(before).restoredProtection);
    semantic = top.patch.semantic ?? semantic;
    if (value === from[side]) {
      host.endTyping();
      host.setState({ draft: from, semantic, quickReply, history: state.history.slice(0, -1) });
      return;
    }
    // This temporary draft never reaches setState. Read its choice offsets
    // before the next candidate changes the native review windows.
    captureChoiceBases(from, semantic.long);
    next.direction = direction;
    const inverse = restored.utf16_splices?.[0];
    if (inverse && typed?.base === before[side] && restored.splices.length === 1) {
      const start = inverse.from_u16, end = start + inverse.text.length;
      const insert = value.slice(start, end + value.length - from[side].length);
      typed = { base: from[side], ranges: [{ from: start, to: end, insert }] };
    }
  }
  if (options.changes) edits = options.changes.map(({ start, oldEnd, inserted }) => ({ side, start, end: oldEnd, text: inserted })).reverse();
  const raw = fastDirect
    ? rawValue.ranges.map(({ from: start, to: end, insert }) => ({
      side, start, end, text: insert,
      transfer: rawValue.transfer || undefined, pasted: rawValue.pasted,
    })).reverse()
    : typed?.base === from[side] && typed.ranges.length && (direct || applyRanges(typed.base, typed.ranges) === value)
      ? typed.ranges.map(({ from: start, to: end, insert }) => ({ side, start, end, text: insert,
        transfer: typed!.transfer || undefined, pasted: typed!.pasted })).reverse() : null;
  if (raw) edits = session.isBmp(side) ? raw : raw.map(e => ({
    ...e, start: session.utf16ToScalar(side, e.start), end: session.utf16ToScalar(side, e.end),
  }));
  edits ??= replacements(from, next);
  const e = edits[0];
  if (!e) return;
  const ranges = rangesOf(edits);
  const splice = ranges.length === 1 ? ranges[0] : undefined;
  if (side === 'source' && raw?.length === 1 && !next.direction) {
    editDirection(from, next, e.start === e.end ? '' : session.readSlice(side, e.start, e.end), e.text);
  }
  const beforeHasSource = hasSourceText(before);
  const replacedSource = side === 'source' && splice?.start === 0 && splice.oldEnd === projection(from).stats.source_chars;
  const now = host.clock.now();
  const typing = host.rt.lastTyping;
  const single = options.coalesce !== false && !e.transfer && !e.pasted && !composing && !ime && splice
    && Math.max(splice.oldEnd, splice.newEnd) - splice.start <= 1;
  const adjacent = single && typing?.side === side && now - typing.at <= TYPING_COALESCE_MS
    && (typing.end === e.start || typing.end === e.end);
  if (!adjacent) host.endTyping();
  const group = adjacent && typing?.group || (single && (e.inferred || e.start !== e.end) ? {} : undefined);
  const utf16 = !direct && !ime
    ? (raw ? raw.map(r => ({ side: r.side, from_u16: r.start, to_u16: r.end, text: r.text })) : mapEditsToUtf16(session, edits))
    : undefined;
  groupWrites(session, group);
  const step = raw ? raw.length === 1 && !e.transfer
    ? session.editUtf16(side, raw[0].start, raw[0].end, e.text, { coalesce: !!adjacent && !group, pasted: e.pasted })
    : session.editBatch(raw, false, 'utf16')
    : session.editBatch(edits);
  if (utf16?.length && !step.utf16_splices?.length) step.utf16_splices = utf16;
  if (side === 'source' && beforeHasSource && !unchangedText && state.workspaceMode === 'manuscript'
    && (!step.stats.source_non_ws_chars || replacedSource)) next.direction = null;
  project(next, session, step, projection(from).restoredProtection);
  if (fastDirect && nextDepth >= MAX_LAZY_DEPTH) {
    next[side] = session.readText(side);
    delete lazyCells.get(next)?.[side];
  }
  const crlf = options.eol === '\r\n' || (!direct && rawValue.includes('\r\n'));
  const patch = priorFields(state, next);
  if (crlf) Object.assign(patch, { sourceEol: state.sourceEol, targetEol: state.targetEol });
  const history = (ime || (adjacent && step.step_id === projection(before).step)) && top?.kind === 'session'
    ? [...state.history.slice(0, -1), { ...top, patch: { ...patch, ...top.patch } }]
    : host.pushUndo(patch, true).history;
  host.rt.lastTyping = single && splice ? { side, at: now, end: splice.newEnd, group } : null;
  host.rt.composingSide = composing ? side : null;
  const nextSemantic = mapSemanticEdit(semantic, from, next, { [side]: ranges }) as SemanticState;
  const activeStream = host.rt.activeStream;
  const preserveTargetStream = side === 'target' && activeStream !== null && !activeStream.abort.signal.aborted;
  if (preserveTargetStream) {
    // Keep streaming translation alive when the user edits the target editor; late segment and
    // complete events see `userEditedTarget: true` and never overwrite the user's manual edits.
    activeStream.userEditedTarget = true;
  } else {
    abortActiveStream(host);
    host.rt.docAbort?.abort();
    host.rt.docAbort = null;
    host.rt.docGeneration += 1;
  }
  const nextStreamState: TranslationStreamState | null = side === 'source'
    ? null
    : preserveTargetStream && state.translationStream
      ? { ...state.translationStream, userEditedTarget: true }
      : state.translationStream;
  host.setState({
    history,
    phase: preserveTargetStream ? state.phase : 'idle',
    translating: preserveTargetStream ? state.translating : false,
    translationStream: nextStreamState,
    error: null,
    generation: preserveTargetStream ? state.generation : host.rt.docGeneration,
    inFlight: preserveTargetStream ? state.inFlight : false,
    draft: next,
    sourceRevision: side === 'source' && !unchangedText ? state.sourceRevision + 1 : state.sourceRevision,
    targetRevision: side === 'target' && !unchangedText ? state.targetRevision + 1 : state.targetRevision,
    ...(crlf
      ? side === 'source'
        ? { sourceEol: '\r\n' as const, ...(!hasTargetText(before) ? { targetEol: '\r\n' as const } : {}) }
        : { targetEol: '\r\n' as const }
      : {}),
    editorSplices: !direct && !ime ? { base: before, edits } : undefined,
    quickReply: side === 'source' && state.quickReply !== undefined ? null : undefined,
    semantic: nextSemantic,
    notice: state.reports.length ? 'editedText' : '',
    contextTrimmed: false,
    tmReceipt: null,
  });
}

export function setDirection(host: WorkbenchHost, direction: Draft['direction']): void {
  const { draft } = host.getState();
  const next = { ...draft, direction };
  if (directionOf(next) === directionOf(draft)) {
    shareProjection(draft, next);
    host.setState({ draft: next, quickReply: host.getState().quickReply });
  } else editDraft(host, next, 'directionChanged');
}

/** One editor history step for any pairing decision. The table in older
 * workfiles is an input. Native units survive re-pairing and reordering
 * even when the old ordered list could not represent those links. */
export function recordAlignment(
  host: WorkbenchHost, source: Span | null, target: Span | null,
  action: PairAction = 'align', shown = host.getState().draft,
): boolean {
  const { draft, run, pairTranslating, tmPreparing, inFlight } = host.getState();
  if (shown !== draft || tmPreparing || inFlight || isRunActive(run, pairTranslating)) return false;
  const both = action === 'align' || action === 'order';
  if (action !== 'confirm' && (!source || !source.text.trim() || (both && !target?.text.trim()))) {
    host.setState({ notice: both ? 'alignmentHint' : 'selectSourceFirst' });
    return false;
  }
  const checked = checkedBeforePairing(host.getState());
  const next: Draft = { ...draft, alignments: null };
  try {
    host.endTyping();
    groupWrites(host.session);
    const step = query<ManuscriptStep>(host.session, action === 'confirm' ? { op: 'confirm_order' }
      : { op: 'align', pairs: [{ source, target: both ? target : null }], action });
    project(next, host.session, step, projection(draft).restoredProtection && legacyProtection(host.session));
  } catch {
    host.setState({ notice: 'alignmentInvalid' });
    return false;
  }
  editDraft(host, next, {
    confirm: 'alignmentRecorded', order: 'alignmentRecorded', align: 'alignmentRecorded', release: 'alignmentRemoved',
    pending: 'alignmentWaiting', omit: 'alignmentSkipped',
  }[action], action, checked);
  return true;
}

export function applyMemorySuggestion(host: WorkbenchHost, activeIndex: number, suggestionText: string): boolean {
  const state = host.getState();
  const { draft, reports } = state;
  const sourceSegments = memorySlots(draft);
  const slot = sourceSegments[activeIndex];
  const applied = slot && adopt(draft, [{ slot, text: suggestionText }]);
  if (!applied) return false;
  const nextDraft = applied.draft;
  const message = reports.length ? 'editedText' : '';
  const recordPromptRef = Boolean(
    state.capabilities?.includes(CAPABILITY_PROMPT_REFERENCES) && state.includePromptReferences,
  );
  const { sourceRevision: nextSourceRevision, targetRevision: nextTargetRevision } = nextDraftRevisions(state, nextDraft);
  const segmentSourceText = slot.sourceText;
  const delivery = recordPromptRef && receiptAt(nextDraft, slot.sourceSpan.start);
  host.commit({
    draft: nextDraft,
    splices: { target: applied.splices },
    notice: message,
    remember: true,
    extraPatch: () => {
      if (!delivery) return { tmReceipt: null };
      const segRecord: PromptReferenceRecord = {
        scope: 'segment',
        segmentIndex: activeIndex,
        entryKind: 'tm_reuse',
        translationKind: 'tm',
        sourceText: segmentSourceText,
        targetText: suggestionText,
        sourceRevision: nextSourceRevision,
        targetRevision: nextTargetRevision,
        references: emptyPromptReferencesData(),
        requestId: null,
      };
      const patch: Partial<WorkbenchSnapshot> = {
        tmReceipt: null,
        segmentPromptReferences: {
          ...host.getState().segmentPromptReferences,
          [delivery.receipt]: segRecord,
        },
      };
      if (sourceSegments.length === 1) {
        patch.documentPromptReference = {
          receipt: delivery.receipt,
          scope: 'document',
          segmentIndex: null,
          entryKind: 'tm_reuse',
          translationKind: 'tm',
          sourceText: draft.source,
          targetText: nextDraft.target,
          sourceRevision: nextSourceRevision,
          targetRevision: nextTargetRevision,
          references: emptyPromptReferencesData(),
          requestId: null,
        };
      }
      return patch;
    },
  });
  return true;
}

export function chooseFinding(host: WorkbenchHost, finding: Finding, candidate: Candidate | null): void {
  const { draft, choices, imported, reports } = host.getState();
  const latest = reports.at(-1) ?? null;
  const sourceCompatible = !!latest?.trusted && latest.source === draft.source && latest.direction === directionOf(draft);
  if (!sourceCompatible || !latest) return;
  const span = recoverSpan(latest.source, finding.source_span, draft.source);
  if (!span) return;
  const selected = makeChoice({
    source: draft.source, direction: directionOf(draft), alignments: reviewAlignments(draft),
    report: latest.report, finding: { ...finding, source_span: span }, candidate,
  });
  const existing = choices.findIndex(c => {
    const recovered = recoverSpan(c.source, c.source_span, draft.source);
    return !!recovered && mentionId(recovered) === mentionId(span);
  });
  if (existing < 0 && choices.length >= MAX_CHOICES) {
    host.setState({ notice: 'choiceLimit' });
    return;
  }
  const { history } = host.pushUndo({ choices, imported });
  host.rt.docAbort?.abort();
  host.rt.docAbort = null;
  host.rt.docGeneration += 1;
  const nextChoices = existing < 0 ? [...choices, selected] : choices.map((c, i) => (i === existing ? selected : c));
  const nextImported = existing < 0 ? imported : imported.filter(c => c !== choices[existing]);
  host.setState({
    history,
    phase: 'idle',
    translating: false,
    error: null,
    generation: host.rt.docGeneration,
    inFlight: false,
    choices: nextChoices,
    imported: nextImported,
    notice: 'choiceStaged',
  });
}

export function removeChoice(host: WorkbenchHost, index: number): void {
  const { choices, imported } = host.getState();
  const targetChoice = choices[index];
  if (!targetChoice) return;
  const { history } = host.pushUndo({ choices, imported });
  host.rt.docAbort?.abort();
  host.rt.docAbort = null;
  host.rt.docGeneration += 1;
  host.setState({
    history,
    phase: 'idle',
    translating: false,
    error: null,
    generation: host.rt.docGeneration,
    inFlight: false,
    choices: choices.filter((_, j) => index !== j),
    imported: imported.filter(c => c !== targetChoice),
  });
}

function confirmableChoiceTarget(host: WorkbenchHost, index: number): { finding: Finding; candidate: Candidate | null } | null {
  const { draft, choices, reports } = host.getState();
  const choice = choices[index];
  const latest = reports.at(-1) ?? null;
  const sourceCompatible = !!latest?.trusted && latest.source === draft.source && latest.direction === directionOf(draft);
  if (!choice || !sourceCompatible || !latest || latest.report.truncated) return null;
  const span = recoverSpan(choice.source, choice.source_span, draft.source);
  if (!span) return null;
  const finding = latest.report.findings.find(f => f.id === mentionId(span));
  if (!finding) return null;
  if (choice.choice === 'not_a_term') return { finding, candidate: null };
  const candidate = choice.candidate
    ? finding.candidates.find(c => c.candidate_id === choice.candidate!.candidate_id
        && c.zh === choice.candidate!.zh && c.en === choice.candidate!.en && c.category === choice.candidate!.category) ?? null
    : null;
  return candidate ? { finding, candidate } : null;
}

export function canConfirmChoice(host: WorkbenchHost, index: number): boolean {
  return confirmableChoiceTarget(host, index) !== null;
}

export function confirmChoice(host: WorkbenchHost, index: number): boolean {
  const target = confirmableChoiceTarget(host, index);
  if (!target) return false;
  chooseFinding(host, target.finding, target.candidate);
  return true;
}

export function isRevisionEligible(host: WorkbenchHost, finding: Finding, candidate: Candidate): boolean {
  const { draft, reports } = host.getState();
  const latest = reports.at(-1) ?? null;
  return !!latest?.trusted && latest.report.rule_version === 'review-v2' && !latest.report.truncated
    && latest.source === draft.source && latest.target === draft.target && latest.direction === directionOf(draft)
    && JSON.stringify(latest.alignments) === JSON.stringify(reviewAlignments(draft))
    && finding.target_span === null && validSpan(finding.source_span, draft.source)
    && latest.report.findings.includes(finding) && finding.candidates.includes(candidate);
}

function commitTargetSplice(host: WorkbenchHost, target: string, start: number, end: number, length: number): void {
  const { draft, reports } = host.getState();
  host.commit({
    draft: { ...draft, target, alignments: null },
    splices: { target: [{ start: scalarOffset(start), oldEnd: scalarOffset(end), newEnd: scalarOffset(start + length) }] },
    notice: reports.length ? 'editedText' : '',
  });
}

export function applyTargetRevision(host: WorkbenchHost, input: TargetRevisionCommand): TargetRevisionResult {
  const state = host.getState();
  const latest = state.reports.at(-1) ?? null;
  const isCurrent = state.generation === input.generation
    && !state.inFlight
    && latest === input.snapshot
    && state.draft === input.draft
    && state.choices === input.choices
    && state.imported === input.imported
    && isRevisionEligible(host, input.finding, input.candidate);
  if (!isCurrent) {
    host.setState({ notice: 'revisionStale' });
    return { status: 'stale' };
  }
  const replacement = directionOf(input.draft) === 'en' ? input.candidate.en : input.candidate.zh;
  const result = spliceOccurrence(state.draft.target, input.fragment, input.selected, replacement);
  if (result.error || result.target === undefined || !result.span) {
    return { status: 'invalid', error: result.error };
  }
  const selected = input.selected!;
  commitTargetSplice(host, result.target, selected.start, selected.end, scalarLength(replacement));
  return { status: 'applied', target: result.target, span: result.span };
}

export function replaceTerm(host: WorkbenchHost, finding: Finding, candidate: Candidate): void {
  const { draft, reports } = host.getState();
  const latest = reports.at(-1) ?? null;
  const sourceCompatible = !!latest?.trusted && latest.source === draft.source && latest.direction === directionOf(draft);
  if (!latest || latest.target !== draft.target || !sourceCompatible || !finding.target_span) return;
  const parts = highlightSegments(draft.target, finding.target_span);
  const forms = finding.candidates.flatMap(c => [c.zh, c.en]);
  if (!parts || !forms.includes(finding.target_span.text)) return;
  const replacement = directionOf(draft) === 'en' ? candidate.en : candidate.zh;
  const result = spliceOccurrence(draft.target, finding.target_span.text, finding.target_span, replacement);
  if (result.error === 'revisionTooLong') host.setState({ notice: 'revisionTooLong' });
  if (result.target !== undefined) {
    commitTargetSplice(host, result.target, finding.target_span.start, finding.target_span.end, scalarLength(replacement));
  }
}

export function saveManuscript(draft: Draft): SavedManuscript {
  const { session, restoredProtection } = projection(draft);
  return { state: JSON.parse(session.saveStateJson(true)),
    protection: restoredProtection ? session.protection(null, false, true) as object[] : undefined };
}

function reopen(draft: Draft, saved: SavedManuscript, file: Pick<PendingWorkfile, 'structuredFormat' | 'formatEnvelope'>) {
  const session = openSession(draft.source, draft.target, {
    state: saved.state, format_envelope: file.structuredFormat ? file.formatEnvelope : null,
  });
  if (saved.protection?.length) session.request({ op: 'restore_protection', entries: saved.protection, version: 3 });
  project(draft, session, undefined, !!saved.protection?.length);
}

export function replacement(host: WorkbenchHost, serial: number, keepRedo = false): Replacement {
  const { draft, choices, imported, semantic, formatEnvelope, entityProfiles, reports, structuredFormat,
    importedCanonical, downloadedCanonical, sourceEol, targetEol, quickReply } = host.getState();
  const entry: Replacement = { kind: 'replace', serial, draft, choices, imported, semantic, formatEnvelope, entityProfiles,
    reports, structuredFormat, importedCanonical, downloadedCanonical, sourceEol, targetEol, quickReply };
  const view = summary(draft);
  if (view) {
    groupWrites(view.session);
    // At step zero the journal can still hold the edits just undone.
    if (view.step || keepRedo) entry.session = view.session;
    else {
      entry.manuscript = saveManuscript(draft);
      releaseSession(draft);
    }
  }
  return entry;
}

function restoreFile(host: WorkbenchHost, entry: Replacement, patch: Partial<WorkbenchSnapshot>, copy = false) {
  const { draft, session, manuscript, semantic, choices, imported, reports, structuredFormat, formatEnvelope,
    entityProfiles, importedCanonical, downloadedCanonical, sourceEol, targetEol, quickReply } = entry;
  const next = copy ? { ...draft } : draft;
  // A checkpoint copy can outlive many replacements. Forks would share
  // a bounded handle table with every retained predecessor.
  if (session && copy) reopen(next, saveManuscript(draft), entry);
  else if (manuscript) reopen(next, manuscript, entry);
  host.replaceDocumentState({ ...patch, draft: next, choices, imported, reports, structuredFormat, formatEnvelope,
    entityProfiles, importedCanonical, downloadedCanonical, sourceEol, targetEol, quickReply }, semantic);
}

function travel(host: WorkbenchHost, redo: boolean) {
  host.endTyping();
  const state = host.getState();
  const step = (redo ? host.rt.future : state.history).at(-1);
  if (!step) return false;
  const { serial, kind } = step;
  if (!redo && state.run.kind === 'translate' && host.rt.translateRun?.serials.includes(serial)) host.resetRun();
  const patch: Partial<WorkbenchSnapshot> = {
    notice: redo ? 'redoLocal' : kind === 'replace' ? 'undoWithReports' : 'undoLocal',
    ...(!redo && state.lastSemanticAction?.marker === serial ? { lastSemanticAction: null } : {}),
    ...(!redo && state.lastAutoPropagate?.undoSerial === serial ? { lastAutoPropagate: null } : {}),
  };
  const move = (inverse: TimelineStep) => {
    if (redo) {
      host.rt.future.pop();
      patch.history = [...state.history, inverse];
    } else {
      host.rt.future.push(inverse);
      patch.history = state.history.slice(0, -1);
    }
  };
  if (step.kind === 'replace') {
    const inverse = replacement(host, serial, !redo && host.rt.future.length > 0);
    const cp = state.documentCheckpoint;
    if (cp?.entry === step) {
      inverse.checkpoint = { kind: cp.kind, createdAt: cp.createdAt };
      patch.documentCheckpoint = null;
    } else if (step.checkpoint) patch.documentCheckpoint = { ...step.checkpoint, entry: inverse };
    move(inverse);
    restoreFile(host, step, patch);
    return true;
  }

  abortActiveStream(host);
  host.rt.docAbort?.abort();
  host.rt.docAbort = null;
  host.rt.docGeneration += 1;
  const { direction, alignments, protection, ...fields } = step.patch;
  // An omitted native review baseline was empty. If checks arrived later,
  // restore only those still attached to the same untouched occurrences.
  if (kind === 'session' && !fields.semantic && hasReview(state.semantic)) fields.semantic = emptySemantic() as SemanticState;
  const inverse: MetaDelta = {};
  for (const key of Object.keys(fields) as (keyof typeof fields)[]) Object.assign(inverse, { [key]: state[key] });
  const before = state.draft;
  const draft = { ...before };
  if (direction !== undefined) { inverse.direction = before.direction; draft.direction = direction; }
  if (alignments !== undefined) { inverse.alignments = before.alignments; draft.alignments = alignments; }
  if (kind === 'session') {
    const { session } = host;
    groupWrites(session);
    if (fields.semantic && state.semantic.long !== fields.semantic.long && state.semantic.long.records.some(r => r.status === 'done')) {
      reviewOrigins(before);
    }
    const restored = redo ? session.redo() : session.undo();
    draft.source = replayText(before.source, 'source', restored);
    draft.target = replayText(before.target, 'target', restored);
    const legacy = projection(before).restoredProtection;
    if (protection !== undefined) inverse.protection = legacy;
    project(draft, session, restored, protection ?? legacy, true);
    patch.draft = draft;
    if (restored.splices.length) patch.editorSplices = { base: before, edits: restored.splices };
    if (fields.semantic) {
      const long = restoreCheckedWindows(state.semantic.long, before, fields.semantic.long, draft);
      if (long !== fields.semantic.long) fields.semantic = { ...fields.semantic, long };
    }
  } else if (direction !== undefined || alignments !== undefined) {
    shareProjection(before, draft);
    patch.draft = draft;
  }
  move({ kind: step.kind, serial, patch: inverse });
  host.setState({ ...patch, ...fields, phase: 'idle', translating: false, translationStream: null, error: null,
    generation: host.rt.docGeneration, inFlight: false, contextTrimmed: false, tmReceipt: null });
  return true;
}

export function undoStep(host: WorkbenchHost): void {
  const state = host.getState();
  const plan = host.rt.translateRun;
  if (plan?.staged && state.run.kind === 'translate' && isRunActive(state.run)
    && state.draft.source === plan.source && state.draft.target === plan.expectedTarget) {
    host.resetRun();
    return;
  }
  if (state.tmPreparing && state.draft === host.rt.tmPrepareReplaceDraft) {
    host.rt.tmPrepareAbort?.abort();
    host.setState({ tmPreparing: false });
    return;
  }
  travel(host, false);
}

export function redoStep(host: WorkbenchHost): boolean {
  return travel(host, true);
}

export function restoreDocumentCheckpoint(host: WorkbenchHost): boolean {
  const cp = host.getState().documentCheckpoint;
  if (!cp) return false;
  const { history } = host.pushDocumentUndo();
  restoreFile(host, cp.entry, { history, documentCheckpoint: null, notice: 'restoredCheckpoint' }, true);
  return true;
}

export function replaceWithText(host: WorkbenchHost, text: string, notice: NoticeState = 'importedSourceText'): void {
  const eol = detectEol(text);
  const { history: nextHistory, checkpoint } = host.pushDocumentUndo('replace');
  const textDraft: Draft = { source: toLf(text), target: '', direction: keptPick(host.getState()), alignments: null };
  host.replaceDocumentState({
    draft: textDraft,
    sourceEol: eol,
    targetEol: eol,
    choices: [],
    imported: [],
    reports: [],
    history: nextHistory,
    documentCheckpoint: checkpoint,
    importedCanonical: null,
    structuredFormat: null,
    notice,
  }, emptySemantic() as SemanticState);
}

export function replaceWithStructured(host: WorkbenchHost, pending: PendingStructuredImport): void {
  const { history: nextHistory, checkpoint } = host.pushDocumentUndo(pending.notice === 'structuredColumnsUpdated' ? 'replace' : 'import');
  const nextDraft: Draft = {
    source: pending.source,
    target: pending.target,
    direction: keptPick(host.getState()),
    alignments: pending.alignments,
  };
  project(nextDraft, openSession(pending.source, pending.target, {
    format_envelope: pending.formatEnvelope,
    ...(pending.cellPairs?.length ? { units: pending.cellPairs } : { alignments: pending.alignments }),
  }));
  host.replaceDocumentState({
    draft: nextDraft,
    choices: [],
    imported: [],
    reports: [],
    history: nextHistory,
    documentCheckpoint: checkpoint,
    importedCanonical: null,
    structuredFormat: pending.envelope,
    formatEnvelope: pending.formatEnvelope,
    notice: pending.notice,
    workspaceMode: 'manuscript',
  }, emptySemantic() as SemanticState);
}

export async function setStructuredCsvColumns(
  host: WorkbenchHost,
  sourceColIndex: number,
  targetColIndex: number,
  options: { force?: boolean } = {},
): Promise<StructuredColumnChangeOutcome> {
  const attempt = ++host.rt.columnChangeAttempt;
  const state = host.getState();
  const current = state.structuredFormat;
  if (!current || (current.kind !== 'csv' && current.kind !== 'tsv')) return { status: 'error' };
  if (current.sourceColIndex === sourceColIndex && current.targetColIndex === targetColIndex) {
    return { status: 'unchanged' };
  }
  const mineGen = host.rt.docGeneration;
  const mineEpoch = host.rt.documentEpoch;
  const mineImport = host.rt.importAttempt;
  try {
    const next = await reconfigureCsvColumns(current, sourceColIndex, targetColIndex);
    const live = host.getState();
    if (
      host.rt.disposed
      || host.rt.columnChangeAttempt !== attempt
      || host.rt.importAttempt !== mineImport
      || host.rt.docGeneration !== mineGen
      || host.rt.documentEpoch !== mineEpoch
      || live.structuredFormat !== current
    ) {
      return { status: 'unchanged' };
    }
    const pendingStructured: PendingStructuredImport = {
      ...next,
      formatEnvelope: live.formatEnvelope ? formatEnvelopeOf(next.envelope, live.formatEnvelope.raw) : null,
      notice: 'structuredColumnsUpdated',
    };
    const hasUnsavedColumnEdits = !options.force && (
      live.draft.source !== current.initialSource
      || live.draft.target !== current.initialTarget
      || protectedParagraphs(live.draft) > 0
      || live.entityProfiles.length > 0
      || live.choices.length > 0
      || live.reports.length > 0
      || live.semantic.decisions.length > 0
      || live.semantic.results.length > 0
      || longHoldsWork(live.semantic.long)
    );
    if (hasUnsavedColumnEdits) {
      return { status: 'needs_confirm', pendingStructured };
    }
    replaceWithStructured(host, pendingStructured);
    return { status: 'updated' };
  } catch (cause) {
    const live = host.getState();
    if (
      !host.rt.disposed
      && host.rt.columnChangeAttempt === attempt
      && host.rt.importAttempt === mineImport
      && host.rt.docGeneration === mineGen
      && host.rt.documentEpoch === mineEpoch
      && live.structuredFormat === current
    ) {
      host.setState({ error: errorFrom(cause, 'structured_invalid_csv') });
    }
    return { status: 'error' };
  }
}

export function replaceWithWorkfile(host: WorkbenchHost, pending: PendingWorkfile): void {
  if (pending.manuscript) reopen(pending.draft, pending.manuscript, pending);
  else if (pending.draft === host.getState().draft) {
    const draft = { ...pending.draft };
    reopen(draft, saveManuscript(pending.draft), pending);
    pending = { ...pending, draft };
  }
  const { history: nextHistory, checkpoint } = host.pushDocumentUndo('import');
  host.replaceDocumentState({
    draft: pending.draft,
    sourceEol: pending.sourceEol ?? '\n',
    targetEol: pending.targetEol ?? '\n',
    choices: pending.choices,
    imported: pending.choices,
    reports: pending.reports,
    history: nextHistory,
    documentCheckpoint: checkpoint,
    importedCanonical: pending.fromLocalDraft ? null : pending.importedBody,
    structuredFormat: pending.structuredFormat ?? null,
    formatEnvelope: pending.formatEnvelope ?? null,
    entityProfiles: pending.entityProfiles ? pending.entityProfiles.map(profile => ({ ...profile })) : [],
    notice: pending.notice ?? (pending.fromLocalDraft ? 'restoredLocalDraft' : 'imported'),
    workspaceMode: 'manuscript',
  }, pending.semantic);
  if (host.getState().importedCanonical) rememberSave(host.getState(), 'import', host.getState().importedCanonical);
}

export function clearDraft(host: WorkbenchHost): boolean {
  const { draft, choices, reports, semantic, formatEnvelope, entityProfiles, workspaceMode } = host.getState();
  if (!workPresent(draft, choices, reports, semantic, formatEnvelope, entityProfiles)) return false;
  const { history: nextHistory, checkpoint } = host.pushDocumentUndo('clear');
  host.replaceDocumentState({
    draft: { ...EMPTY_DRAFT, direction: workspaceMode === 'quick' ? draft.direction : null },
    choices: [],
    imported: [],
    reports: [],
    history: nextHistory,
    documentCheckpoint: checkpoint,
    structuredFormat: null,
    formatEnvelope: null,
    entityProfiles: [],
    notice: 'clearedDraft',
  }, emptySemantic() as SemanticState);
  return true;
}

export async function checkDocument(host: WorkbenchHost, withChoices = true, options: { reviewsClosed?: boolean } = {}): Promise<void> {
  const { draft } = host.getState();
  const { source, target } = draft;
  const direction = directionOf(draft);
  const validInput = hasSourceContent(draft) && hasTargetContent(draft) && !isLong(draft);
  if (!validInput || options.reviewsClosed) return;

  const { latest, submitted, ready } = reviewSelection(host.getState());

  host.discardInFlight();
  const mine = host.rt.docGeneration;
  const abort = new AbortController();
  host.rt.docAbort = abort;
  const resolutions = withChoices ? ready : [];
  host.setState({ phase: 'loading', notice: null, inFlight: true });

  const { alignments } = submitted;
  const body = {
    source, target, direction, review_version: 'review-v2',
    ...(alignments === null ? {} : { alignments }),
    ...(resolutions.length && latest ? {
      resolutions,
      resolution_context: {
        source_revision: latest.report.source_revision,
        rule_version: latest.report.rule_version,
        dictionary_revision: latest.report.dictionary.revision,
        matcher_revision: latest.report.matcher_revision,
      },
    } : {}),
  };
  if (new TextEncoder().encode(JSON.stringify(body)).length > REVIEW_REQUEST_LIMIT) {
    if (host.rt.docAbort === abort) host.rt.docAbort = null;
    host.setState({ phase: 'error', error: { code: 'bodyTooLarge' }, inFlight: false });
    return;
  }

  try {
    const features = host.getState().capabilities === null && host.rt.capabilitiesPromise
      ? await host.requestFeatures()
      : host.reviewFeatures() ?? [];
    if (host.rt.disposed || abort.signal.aborted || host.rt.docGeneration !== mine) return;
    const { response, value } = await host.post('/api/reviews', body, { signal: abort.signal, reviewFeatures: features.length ? features : true });
    if (host.rt.disposed || abort.signal.aborted || host.rt.docGeneration !== mine) return;
    if (!response.ok) {
      const reason = value && typeof value === 'object' && 'reason' in value && typeof value.reason === 'string' ? value.reason : '';
      throw Object.assign(new Error(), { gahReason: reason, gahDetail: failureFields(response, value) });
    }
    if (!validReport(value, source, target, features.includes(REVIEW_FEATURE_AMBIGUOUS_MENTION) ? REPORT_V5 : REPORT_V4)) {
      throw Object.assign(new Error(), { gahCode: 'responseInvalid' });
    }
    const report = value as Report;
    if (report.rule_version !== 'review-v2'
      || !/^[0-9a-f]{64}$/u.test(report.matcher_revision ?? '')
      || report.source_revision !== await revisionOf(source)
      || report.target_revision !== await revisionOf(target)) {
      throw Object.assign(new Error(), { gahCode: 'responseBasisMismatch' });
    }
    if (host.rt.disposed || abort.signal.aborted || host.rt.docGeneration !== mine) return;
    const snapshot: Snapshot = { ...submitted, direction, report, trusted: true, resolutions };
    host.setState({
      reports: [...host.getState().reports.slice(-1), snapshot],
      phase: 'success',
      notice: 'checked',
      inFlight: false,
    });
    host.onPoolRefresh();
  } catch (cause) {
    if (!host.rt.disposed && !abort.signal.aborted && host.rt.docGeneration === mine) {
      const nextError: ErrorState = cause instanceof Error && 'gahReason' in cause
        ? { reason: String((cause as Error & { gahReason?: unknown }).gahReason), kind: 'review', ...detailOf(cause) }
        : cause instanceof Error && 'gahCode' in cause
          ? { code: String((cause as Error & { gahCode?: unknown }).gahCode) }
          : { code: thrownCode(cause) };
      host.setState({ phase: 'error', error: nextError, inFlight: false });
      host.onPoolRefresh();
    }
  } finally {
    if (host.rt.docAbort === abort) host.rt.docAbort = null;
  }
}

function commitCompletedTranslation(host: WorkbenchHost, pending: PendingCompletedTranslation): void {
  const { source, promptRefsOn, reply } = pending;
  const translated = reply.text;
  // What the translation was made into: the direction the service detected, else the one sent. Never stored as a pick.
  const translatedTo = pending.direction;
  const current = host.getState();
  const before = current.draft;
  host.endTyping();
  groupWrites(host.session);
  const translatedDraft: Draft = { ...before, target: translated, alignments: null };
  const { unit } = pending;
  const kind = reply.kind;
  const requestId = reply.request_id;
  const { sourceRevision: nextSourceRevision, targetRevision: nextTargetRevision } = nextDraftRevisions(current, translatedDraft);
  const resolvedReferences = promptRefsOn ? resolvePromptReferences(reply.prompt_references, kind) : null;
  noteReplaced(host.session, translatedDraft, [{
    start: unit.core_start, end: unit.core_end, left: unit.at.start, right: unit.at.end,
    refs: refsFrom(resolvedReferences?.items, translatedTo), drafted: true,
  }]);
  const nextSemantic = mapSemanticEdit(current.semantic, before, translatedDraft) as SemanticState;
  const documentPromptReference: PromptReferenceRecord | null = promptRefsOn && resolvedReferences !== null ? {
    receipt: receiptAt(translatedDraft, unit.core_start)?.receipt,
    scope: 'document',
    segmentIndex: null,
    entryKind: current.workspaceMode === 'quick' ? 'quick' : 'single',
    translationKind: kind,
    sourceText: source,
    targetText: translated,
    sourceRevision: nextSourceRevision,
    targetRevision: nextTargetRevision,
    references: resolvedReferences,
    requestId,
  } : null;
  const { history } = host.pushUndo(priorFields(current, translatedDraft), true);
  host.setState({
    quickReply: { kind, direction: translatedTo, dictionaryMiss: reply.dictionary_miss === true, requestId },
    history,
    draft: translatedDraft,
    semantic: nextSemantic,
    translating: false,
    translationStream: null,
    inFlight: false,
    notice: current.workspaceMode === 'quick' || projection(translatedDraft).deliveryCheck ? null : 'translatedInReview',
    ...(documentPromptReference ? { documentPromptReference } : {}),
  });
}

export function adoptPendingStreamTranslation(host: WorkbenchHost): boolean {
  const state = host.getState();
  const stream = state.translationStream;
  if (!stream || stream.status !== 'ready_unapplied' || !stream.pendingComplete) return false;
  if (stream.pendingComplete.source !== state.draft.source) {
    host.setState({ translationStream: null });
    return false;
  }
  commitCompletedTranslation(host, stream.pendingComplete);
  return true;
}

export function dismissTranslationStream(host: WorkbenchHost): void {
  abortActiveStream(host);
  if (host.getState().translationStream !== null) {
    host.setState({ translationStream: null });
  }
}

export function applyTargetSpansReplacement(
  host: WorkbenchHost,
  spans: readonly Span[],
  replacement: string,
): { appliedCount: number; firstSpan: Span | null } {
  const state = host.getState();
  const applied = applySelectedReplacements(state.draft.target, spans, replacement);
  if (!applied || applied.appliedCount === 0 || applied.nextText === state.draft.target) {
    return { appliedCount: 0, firstSpan: null };
  }
  editText(host, 'target', applied.nextText, {
    coalesce: false,
    changes: applied.changes,
  });
  return { appliedCount: applied.appliedCount, firstSpan: applied.firstSpan };
}

/**
 * Whether `translateInReviewDocument` may take the single-request quick path
 * instead of the unit-planned translation run. Only unstructured plain prose
 * within Core's single-request limit, with no omitted units, no multi-unit TM
 * auto-reuse eligibility, and an empty or explicitly replaceable target may use
 * it; every structured file (`structuredFormat` or `formatEnvelope`) and every
 * partial/multi-unit manuscript goes through the unified run pipeline.
 */
export function allowsSingleRequestTranslation(input: {
  source: string;
  target: string;
  workspaceMode: WorkbenchSnapshot['workspaceMode'];
  structuredFormat: WorkbenchSnapshot['structuredFormat'];
  formatEnvelope: WorkbenchSnapshot['formatEnvelope'];
  unitCount: number;
  omittedCount: number;
  hasTmEntries: boolean;
  replace: boolean;
  priorQuick: boolean;
}): boolean {
  if (input.structuredFormat !== null || input.formatEnvelope !== null) return false;
  if (scalarLength(input.source) > 2000) return false;
  if (input.omittedCount > 0) return false;
  const manuscript = input.workspaceMode === 'manuscript';
  const hasTarget = !!input.target.trim();
  const targetAllowsQuick = !hasTarget || !manuscript || input.replace || input.priorQuick;
  const noMultiUnitTm = !manuscript || input.unitCount <= 1 || !input.hasTmEntries;
  return targetAllowsQuick && noMultiUnitTm;
}

export async function translateInReviewDocument(host: WorkbenchHost, options: { translationClosed?: boolean; replace?: boolean } = {}): Promise<void> {
  const state = host.getState();
  const { draft, phase, translating, tmPreparing, run, pairTranslating } = state;
  const { source, target, alignments } = draft;
  const direction = directionOf(draft);
  if (
    !hasSourceContent(draft)
    || phase === 'loading'
    || translating
    || tmPreparing
    || isRunActive(run, pairTranslating)
    || options.translationClosed
  ) return;
  // The same unit plan applies to a reopened file, a fresh edit and an undo.
  // Replacing means the user explicitly chose the whole manuscript.
  const hasTarget = hasTargetContent(draft);
  const replace = hasTarget && !!options.replace;
  const priorQuick = hasTarget && state.quickReply !== undefined;
  const doc = projection(draft);
  if (!allowsSingleRequestTranslation({
    source,
    target,
    workspaceMode: state.workspaceMode,
    structuredFormat: state.structuredFormat,
    formatEnvelope: state.formatEnvelope,
    unitCount: doc.info.count,
    omittedCount: doc.overview.omitted,
    hasTmEntries: host.currentTmEntries().length > 0,
    replace,
    priorQuick,
  })) {
    if (replace || priorQuick) await host.replaceTranslationByRun();
    else await host.startTranslateRun();
    return;
  }

  host.discardInFlight();
  const mine = host.rt.docGeneration;
  const startEpoch = host.rt.documentEpoch;
  const startTargetRevision = host.getState().targetRevision;
  const abort = new AbortController();
  host.rt.docAbort = abort;
  // Registered before anything is awaited: an edit of the translation from here on keeps the request and is never overwritten.
  const tracker: ActiveTranslationStream = {
    abort, generation: mine, epoch: startEpoch, source, startTargetRevision, userEditedTarget: false, receivedAnySegment: false,
  };
  host.rt.activeStream = tracker;
  host.setState({ translating: true, translationStream: null, notice: null, contextTrimmed: false, inFlight: true, tmReceipt: null });
  const startedAt = host.clock.now();
  // Over the box, also when it holds an older translation: the draft is what that translation is about to become.
  const liveDraft = draftSlot(host, 0);
  const auto = host.getState().workspaceMode === 'quick' && draft.direction === null;
  const gone = () => host.rt.disposed || abort.signal.aborted || host.rt.docGeneration !== mine
    || host.rt.documentEpoch !== startEpoch || host.getState().draft.source !== source;
  const userEdited = () => tracker.userEditedTarget || host.getState().targetRevision !== startTargetRevision;
  const failed = (reason: string, detail: object) => Object.assign(new Error(), { gahReason: reason, gahDetail: detail });
  try {
    const blocked = await documentBlocker(host, source);
    if (gone()) return;
    if (blocked) throw failed(blocked, {});
    const body = documentBody(host, {
      draft: host.getState().draft, ...(auto ? {} : { to: direction }), scope: null, done: [], drafts: true,
    });
    let view: TranslationStreamState = {
      status: 'streaming',
      source,
      direction,
      totalSegments: 1,
      completedSegments: 0,
      stage: 'connecting',
      previewText: '',
      userEditedTarget: userEdited(),
      requestId: null,
      pendingComplete: null,
    };
    const show = (patch: Partial<TranslationStreamState>) => {
      if (gone()) return;
      view = { ...view, ...patch, userEditedTarget: userEdited() };
      host.setState({ translationStream: view });
    };
    show({});
    // Core trims a draft; the checked text keeps the source's leading blank lines.
    const lead = source.slice(0, source.length - source.trimStart().length);
    const ticket = host.rt.translationNumber.take(draft, startEpoch, hasTarget);
    const result = await translateDocument(host.streamPost, body, abort.signal, {
      start: event => show({ direction: event.direction, totalSegments: Math.max(1, event.units), stage: 'starting', requestId: event.request_id }),
      unit: () => show({ stage: 'translating' }),
      draft: text => { if (!gone()) liveDraft.write(lead + text); },
    }, ticket);
    if (gone()) return;
    liveDraft.clear();
    if (!result.ok) {
      const reason = typeof result.body?.reason === 'string' ? result.body.reason : '';
      throw failed(reason, failureFields(result.response, result.body));
    }
    const { segment, start } = result;
    const atSource = offsets(source);
    if (!segment || segment.end > atSource.length || !DOCUMENT_CONTENT.test(segment.text)) throw failed('document_incomplete', {});
    const head = source.slice(0, atSource.unit(segment.core_start));
    const tail = source.slice(atSource.unit(segment.core_end));
    // A quick answer can put back surrounding whitespace, never untranslated prose.
    if (DOCUMENT_CONTENT.test(head) || DOCUMENT_CONTENT.test(tail)) throw failed('document_incomplete', {});
    ticket.finish();
    const text = head + segment.text + tail;
    const at = scalarLength(head);
    const kind = segment.kind === 'noop' || segment.kind === 'exact' || segment.kind === 'fuzzy' || segment.kind === 'llm' ? segment.kind : null;
    const known = host.getState();
    const pending: PendingCompletedTranslation = {
      source,
      direction: start.direction,
      alignments,
      promptRefsOn: promptReferencesOn(known),
      unit: { core_start: segment.core_start, core_end: segment.core_end, at: { start: at, end: at + scalarLength(segment.text) } },
      reply: {
        text,
        kind,
        direction: start.direction,
        dictionary_miss: segment.dictionary_miss === true,
        request_id: start.request_id || null,
        prompt_references: segment.prompt_references,
      },
    };
    if (userEdited()) {
      // Never silently overwrite what the user typed into the translation meanwhile.
      host.setState({
        translating: false,
        inFlight: false,
        translationStream: {
          ...view,
          status: 'ready_unapplied',
          stage: 'complete',
          completedSegments: view.totalSegments,
          previewText: text,
          userEditedTarget: true,
          requestId: pending.reply.request_id,
          pendingComplete: pending,
        },
      });
    } else {
      commitCompletedTranslation(host, pending);
    }
    host.onPoolRefresh();
  } catch (cause) {
    if (!host.rt.disposed && !abort.signal.aborted && host.rt.docGeneration === mine) {
      const nextError: ErrorState = cause instanceof Error && 'gahReason' in cause
        ? { reason: String((cause as Error & { gahReason?: unknown }).gahReason), kind: 'translation', ...detailOf(cause),
          waitedSeconds: Math.max(0, Math.round((host.clock.now() - startedAt) / 1000)) }
        : { code: thrownCode(cause) };
      host.setState({ translating: false, translationStream: null, inFlight: false, error: nextError });
      host.onPoolRefresh();
    }
  } finally {
    liveDraft.clear();
    if (host.rt.activeStream && host.rt.activeStream.abort === abort) host.rt.activeStream = null;
    if (host.rt.docAbort === abort) host.rt.docAbort = null;
  }
}

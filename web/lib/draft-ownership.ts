import { offsets, openSession, query, sessionWriteEpoch, strip, type AlignmentCell, type ManuscriptSessionHandle, type ManuscriptStep, type Plan, type Notice, type SeedUnit } from './ownership.ts';
import { decodeState, encodeState, type TranslationState } from './ownership-state.ts';
import type { Draft, FormatEnvelopeV6, PairView, TranslationPart } from './workbench-model.ts';

type Texts = Pick<Draft, 'source' | 'target' | 'alignments'>;
type Range = { start: number; end: number };

// Selectors share the native step's already computed summaries. Drafts stay
// plain cloneable data. No selector can move the journal to an earlier step.
const summaries = new WeakMap<Texts, ReturnType<typeof summarize>>();
function summarize(session: ManuscriptSessionHandle, step?: ManuscriptStep, restoredProtection = false, replayed = false, targetBoundary = false) {
  const info = step?.info ?? session.info();
  const stats = step?.stats ?? session.unitStats();
  const windows: import('./long-review.ts').ReviewCache = {};
  const hint = info.unchanged ?? info.repeated;
  let plan: Plan | undefined;
  let digest: string | undefined;
  let overview: ReturnType<ManuscriptSessionHandle['overview']> | undefined;
  return {
    session, info, stats, windows, replayed, utf16: step?.utf16_splices, step: step?.step_id ?? 0,
    structural: step ? step.delta.structural_change : true, targetBoundary, review: step?.review, restoredProtection,
    deliveryCheck: hint?.source && hint.target ? { ...hint, source: hint.source, target: hint.target, focus: info.repeated?.focus } : undefined,
    get digest() { return digest ??= session.stateDigest(); },
    get overview() { return overview ??= session.overview(); },
    get planned() { return plan ??= session.plan() as Plan; },
    query<T>(command: Parameters<ManuscriptSessionHandle['request']>[0]): T { return query(session, command); },
  };
}

const current = new WeakMap<ManuscriptSessionHandle, { info: object; epoch: number }>();
const isLiveSession = (session: ManuscriptSessionHandle, info: object) => {
  const live = current.get(session);
  return live !== undefined && live.info === info && live.epoch === sessionWriteEpoch(session);
};
export const summary = (draft: Texts) => summaries.get(draft);
export function project(draft: Texts, session: ManuscriptSessionHandle, step?: ManuscriptStep, protection = false, replayed = false, targetBoundary = false) {
  const value = summarize(session, step, protection, replayed, targetBoundary);
  summaries.set(draft, value);
  current.set(session, { info: value.info, epoch: sessionWriteEpoch(session) });
  return value;
}

// Old lazy review pages can outlive the step, or even the session.
export function readCore(draft: Texts, side: 'source' | 'target', start: number, end: number) {
  const doc = summary(draft);
  if (doc && isLiveSession(doc.session, doc.info)) return doc.session.readSlice(side, start, end);
  const at = offsets(draft[side]);
  return draft[side].slice(at.unit(start), at.unit(end));
}

/** Read a side directly from the live WASM session without materialising an older edit chain. */
export function readLiveText(draft: Texts, side: 'source' | 'target'): string | null {
  const doc = summary(draft);
  return doc && isLiveSession(doc.session, doc.info) ? doc.session.readText(side) : null;
}

export const hasSourceText = (draft: Texts): boolean => {
  const view = summary(draft);
  return view ? view.stats.source_utf16 > 0 : draft.source.length > 0;
};
export const hasTargetText = (draft: Texts): boolean => {
  const view = summary(draft);
  return view ? view.stats.target_utf16 > 0 : draft.target.length > 0;
};
export const hasSourceContent = (draft: Texts): boolean =>
  hasSourceText(draft) && projection(draft).stats.source_non_ws_chars > 0;
export const hasTargetContent = (draft: Texts): boolean =>
  hasTargetText(draft) && projection(draft).stats.target_non_ws_chars > 0;
export const sourceChars = (draft: Texts): number =>
  hasSourceText(draft) ? projection(draft).stats.source_chars : 0;
export const targetChars = (draft: Texts): number =>
  hasTargetText(draft) ? projection(draft).stats.target_chars : 0;

export function projection(draft: Texts) {
  return summary(draft) ?? project(draft, openSession(draft.source, draft.target, { alignments: draft.alignments }));
}

export function shareProjection(before: Texts, after: Texts) {
  const view = summary(before);
  if (view) summaries.set(after, view);
}

export function releaseSession(draft: Texts, session = summary(draft)?.session) {
  if (session) current.delete(session);
  session?.free();
  if (summary(draft)?.session === session) summaries.delete(draft);
}

export function legacyProtection(session: ManuscriptSessionHandle) {
  return !session.info().linked || query<[AlignmentCell[], AlignmentCell[]]>(session, { op: 'layout' })[1]
    .some(c => c.kind === 'loose' || c.kind === 'proposal');
}

export const planOf = (draft: Draft) => projection(draft).planned;
export function isTranslated(draft: Draft): boolean {
  const doc = projection(draft);
  return !doc.info.pending && !doc.deliveryCheck;
}

export function editedByHand(draft: Draft, source?: Range, target?: Range): boolean {
  const span = (r?: Range) => r && [r.start, r.end];
  return projection(draft).query<boolean>({ op: 'edited', source: span(source), target: span(target) });
}

/** Review chips and the pairing list both address the actual source range. */
export function translationPart(item: PairView | TranslationPart): TranslationPart | null {
  if (!('pair' in item)) return item;
  const { index, source, target, status, hard_cut } = item.pair;
  if (status !== 'untranslated' && (status !== 'ready' || hard_cut)) return null;
  return {
    index,
    sourceSpan: { start: source.core_start, end: source.core_end, text: item.sCore },
    targetSpan: status === 'ready' ? { start: target.core_start, end: target.core_end } : null,
  };
}

/** Same document, occurrences, original wording and relative links, even after a shift or a save. */
export function translationKeys(draft: Draft, parts: readonly TranslationPart[]): (string | null)[] {
  return projection(draft).session.reviewKeysForRanges(parts.map(({ sourceSpan: s, targetSpan: t }) =>
    [[s.start, s.end], t ? [t.start, t.end] : [0, 0]]));
}

/** A translation that replaced the whole box: the translation of `units`. */
export function noteReplaced(session: ManuscriptSessionHandle, draft: Draft, units: readonly SeedUnit[]): void {
  // A reply with nothing to pair leaves the box to be read from its texts.
  const source = offsets(draft.source);
  const target = offsets(draft.target);
  const paired = units.every(unit => strip(draft.source.slice(source.unit(unit.start), source.unit(unit.end)))
    && strip(draft.target.slice(target.unit(unit.left), target.unit(unit.right))));
  const step = query<ManuscriptStep>(session, {
    op: 'replace_target', target: draft.target, units: paired ? units : [],
  });
  project(draft, session, step, false);
}

export const pairingKnown = (draft: Draft) => projection(draft).info.linked;

export function canTranslatePart(draft: Draft, { sourceSpan: s, targetSpan: t }: TranslationPart) {
  const at = offsets(draft.source);
  if (s.end > at.length || draft.source.slice(at.unit(s.start), at.unit(s.end)) !== s.text) return false;
  const target = projection(draft).query<([number, number] | [] | null)[]>({ op: 'translations', ranges: [[s.start, s.end]] })[0];
  return t ? target?.[0] === t.start && target[1] === t.end : target?.length === 0;
}

export function sameOwnershipForPairing(before: Draft, after: Draft) {
  return before === after || projection(before).info === projection(after).info;
}

export const noticesToSay = (draft: Draft): readonly Notice[] => projection(draft).overview.notices as Notice[];

/** Serialize the selected step only when requested. */
export function translationStateFor(draft: Draft): TranslationState {
  return encodeState(projection(draft).session, false);
}

/**
 * Hold what an opened manuscript says of who translated what. False when its state does not fit the texts: the draft is
 * then read from them like a file without one.
 */
export function readTranslationState(draft: Draft, value: unknown, formatEnvelope?: FormatEnvelopeV6 | null): boolean {
  const read = decodeState(value, draft.source, draft.target, formatEnvelope);
  project(draft, read ?? openSession(draft.source, draft.target, { alignments: draft.alignments, format_envelope: formatEnvelope }));
  return !!read;
}

export type TextChange = { start: number; oldEnd: number; inserted: string };

import { offsets, openSession, query, strip, type AlignmentCell, type ManuscriptSessionHandle, type ManuscriptStep, type Plan, type Notice, type SeedUnit } from './ownership.ts';
import { decodeState, encodeState, type TranslationState } from './ownership-state.ts';
import type { Draft, FormatEnvelopeV6, PairView, TranslationPart } from './workbench-model.ts';

type Texts = Pick<Draft, 'source' | 'target' | 'alignments'>;
type Range = { start: number; end: number };
type Side = 'source' | 'target';

const liveTextProps: PropertyDescriptorMap = {
  source: { enumerable: true, configurable: true, get(this: LiveDraft) { return readText(this, 'source'); } },
  target: { enumerable: true, configurable: true, get(this: LiveDraft) { return readText(this, 'target'); } },
};

class LiveDraft implements Draft {
  declare source: string;
  declare target: string;
  direction: Draft['direction'];
  alignments: Draft['alignments'];
  constructor(direction: Draft['direction'], alignments: Draft['alignments']) {
    this.direction = direction;
    this.alignments = alignments;
    Object.defineProperties(this, liveTextProps);
  }
}

const summaries = new WeakMap<Texts, ReturnType<typeof summarize>>();
const current = new WeakMap<ManuscriptSessionHandle, { info: object; source: number; target: number }>();

function summarize(
  session: ManuscriptSessionHandle, step?: ManuscriptStep, restoredProtection = false, replayed = false,
  texts?: Partial<Record<Side, string>>, sourceRev = 0, targetRev = 0,
) {
  const info = step?.info ?? session.info();
  const stats = step?.stats ?? session.unitStats();
  const windows: import('./long-review.ts').ReviewCache = {};
  const hint = info.unchanged ?? info.repeated;
  let plan: Plan | undefined, digest: string | undefined;
  let overview: ReturnType<ManuscriptSessionHandle['overview']> | undefined;
  return {
    session, info, stats, windows, replayed, utf16: step?.utf16_splices, step: step?.step_id ?? 0,
    structural: step ? step.delta.structural_change : true, review: step?.review, restoredProtection,
    texts, sourceRev, targetRev,
    deliveryCheck: hint?.source && hint.target ? { ...hint, source: hint.source, target: hint.target, focus: info.repeated?.focus } : undefined,
    get digest() { return digest ??= session.stateDigest(); },
    get overview() { return overview ??= session.overview(); },
    get planned() { return plan ??= session.plan() as Plan; },
    query<T>(command: Parameters<ManuscriptSessionHandle['request']>[0]): T { return query(session, command); },
  };
}

export const summary = (draft: Texts) => summaries.get(draft);

export function project(
  draft: Texts, session: ManuscriptSessionHandle, step?: ManuscriptStep, protection = false, replayed = false,
  texts?: Partial<Record<Side, string>>, changed?: Side | 'both' | 'none',
) {
  const prev = current.get(session);
  const moved = (side: Side) => {
    if (changed) return changed === 'both' || changed === side;
    if (replayed || step?.splices.length) return !!step?.splices.some(s => s.side === side && (s.start !== s.end || s.text.length > 0));
    if (step?.utf16_splices?.length) return step.utf16_splices.some(s => s.side === side && (s.from_u16 !== s.to_u16 || s.text.length > 0));
    return true;
  };
  const sourceRev = !prev ? 0 : prev.source + (moved('source') ? 1 : 0);
  const targetRev = !prev ? 0 : prev.target + (moved('target') ? 1 : 0);
  const value = summarize(session, step, protection, replayed, texts, sourceRev, targetRev);
  summaries.set(draft, value);
  current.set(session, { info: value.info, source: sourceRev, target: targetRev });
  return value;
}

export function sessionDraft(
  session: ManuscriptSessionHandle, step: ManuscriptStep | undefined, direction: Draft['direction'],
  alignments: Draft['alignments'], protection = false, replayed = false,
  texts?: Partial<Record<Side, string>>, changed?: Side | 'both' | 'none',
): Draft {
  const draft = new LiveDraft(direction, alignments);
  project(draft, session, step, protection, replayed, texts, changed);
  return draft;
}

export function withDraftMeta(draft: Draft, patch: Partial<Pick<Draft, 'direction' | 'alignments'>>): Draft {
  const direction = patch.direction !== undefined ? patch.direction : draft.direction;
  const alignments = patch.alignments !== undefined ? patch.alignments : draft.alignments;
  const view = summary(draft);
  if (!view) return { source: draft.source, target: draft.target, direction, alignments };
  const next = new LiveDraft(direction, alignments);
  summaries.set(next, view);
  return next;
}

export function materializeDraft(draft: Draft, patch?: Partial<Draft>): Draft {
  return {
    source: patch?.source !== undefined ? patch.source : readText(draft, 'source'),
    target: patch?.target !== undefined ? patch.target : readText(draft, 'target'),
    direction: patch?.direction !== undefined ? patch.direction : draft.direction,
    alignments: patch?.alignments !== undefined ? patch.alignments : draft.alignments,
  };
}

/** Read a side's full string on demand, caching it on the draft summary. */
export function readText(draft: Texts, side: Side): string {
  const own = Object.getOwnPropertyDescriptor(draft, side);
  if (own && typeof own.value === 'string') return own.value;
  const doc = summary(draft);
  if (!doc) return '';
  const cached = doc.texts?.[side];
  if (cached !== undefined) return cached;
  const live = current.get(doc.session);
  if (!live || live[side] !== (side === 'source' ? doc.sourceRev : doc.targetRev)) {
    throw new Error(`Cannot read ${side} from a superseded or freed session draft`);
  }
  return ((doc.texts ??= {})[side] = doc.session.readText(side));
}

export function isDraftLive(draft: Texts): boolean {
  const doc = summary(draft);
  if (!doc) return true;
  const live = current.get(doc.session);
  return !!live && live.source === doc.sourceRev && live.target === doc.targetRev;
}

/** Read a scalar slice directly from the live session without materializing full text. */
export function readSlice(draft: Texts, side: Side, start: number, end: number): string {
  const doc = summary(draft);
  const live = doc && current.get(doc.session);
  if (doc && live && live[side] === (side === 'source' ? doc.sourceRev : doc.targetRev)) {
    const len = side === 'source' ? doc.stats.source_chars : doc.stats.target_chars;
    const from = Math.max(0, Math.min(len, start));
    const to = Math.max(from, Math.min(len, end));
    return from === to ? '' : doc.session.readSlice(side, from, to);
  }
  const text = readText(draft, side);
  const at = offsets(text);
  const from = Math.max(0, Math.min(at.length, start));
  const to = Math.max(from, Math.min(at.length, end));
  return from === to ? '' : text.slice(at.unit(from), at.unit(to));
}
export const readCore = readSlice;

export type DraftStamp = {
  session: ManuscriptSessionHandle; info: object; step: number; digest: string;
};

export function stampDraft(draft: Draft): DraftStamp {
  const view = projection(draft);
  return { session: view.session, info: view.info, step: view.step, digest: view.digest };
}

export function matchesDraftStamp(stamp: DraftStamp, draft: Draft): boolean {
  const view = summary(draft);
  return !!view && view.session === stamp.session
    && (view.info === stamp.info || (view.replayed && view.step === stamp.step && view.digest === stamp.digest));
}

export const hasSourceText = (draft: Texts): boolean => (summary(draft)?.stats.source_utf16 ?? draft.source.length) > 0;
export const hasTargetText = (draft: Texts): boolean => (summary(draft)?.stats.target_utf16 ?? draft.target.length) > 0;
export const hasSourceContent = (draft: Texts): boolean => hasSourceText(draft) && projection(draft).stats.source_non_ws_chars > 0;
export const hasTargetContent = (draft: Texts): boolean => hasTargetText(draft) && projection(draft).stats.target_non_ws_chars > 0;
export const sourceChars = (draft: Texts): number => (hasSourceText(draft) ? projection(draft).stats.source_chars : 0);
export const targetChars = (draft: Texts): number => (hasTargetText(draft) ? projection(draft).stats.target_chars : 0);

export function projection(draft: Texts) {
  return summary(draft) ?? project(draft, openSession(readText(draft, 'source'), readText(draft, 'target'), { alignments: draft.alignments }));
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
  const targetText = readText(draft, 'target');
  const target = offsets(targetText);
  const paired = units.every(unit => strip(session.readSlice('source', unit.start, unit.end))
    && strip(targetText.slice(target.unit(unit.left), target.unit(unit.right))));
  const step = query<ManuscriptStep>(session, {
    op: 'replace_target', target: targetText, units: paired ? units : [],
  });
  project(draft, session, step, false);
}

export const pairingKnown = (draft: Draft) => projection(draft).info.linked;

export function canTranslatePart(draft: Draft, { sourceSpan: s, targetSpan: t }: TranslationPart) {
  const doc = projection(draft);
  if (s.end > doc.stats.source_chars || readSlice(draft, 'source', s.start, s.end) !== s.text) return false;
  const target = doc.query<([number, number] | [] | null)[]>({ op: 'translations', ranges: [[s.start, s.end]] })[0];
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

import { createRawTextMapper, type RawTextMapper } from '../../../lib/editor-coords.ts';
import { isAmbiguousMention, termSegments } from '../../../lib/long-review.ts';
import type { judgedReport, StructureView } from '../../../lib/structure-layer';
import {
  scalarOffset,
  type Draft,
  type Finding,
  type Span,
  type LongState,
  type Placed,
  type SessionBasis,
  type Snapshot,
} from '../../../lib/workbench-model.ts';
import type { EditorHighlight } from '../editor-surface';

export type WorkspaceHighlightInput = {
  source: string;
  target: string;
  draft: Draft;
  basis: SessionBasis;
  reviewFeatures: string[] | null;
  current: boolean;
  judged: ReturnType<typeof judgedReport> | null;
  latest: Snapshot | null;
  longDocument: boolean;
  long: LongState;
  layer1: StructureView[];
  placed: Placed[];
  activeSemanticId: string | null;
};

type HighlightMessages = {
  rules: Record<string, string>;
  categories: Record<string, string>;
};

export const WORKSPACE_HIGHLIGHT_CAP = 400;

export type WorkspaceHighlights = {
  /** `null` while deferred highlight computation lags behind current text; `[]` when genuinely empty. */
  sourceHighlights: EditorHighlight[] | null;
  targetHighlights: EditorHighlight[] | null;
  /** Number of verified highlights omitted because the per-side cap (400) was reached. */
  omittedHighlights: number;
};

export function buildWorkspaceHighlights(
  snap: WorkspaceHighlightInput,
  quick: boolean,
  currentSource: string,
  currentTarget: string,
  labels: HighlightMessages,
): WorkspaceHighlights {
  if (quick) return { sourceHighlights: [], targetHighlights: [], omittedHighlights: 0 };
  // Never paint deferred highlights computed for a previous text onto freshly edited text.
  // Return `null` (pending) rather than `[]` so CM6 preserves its locally mapped highlights
  // until the deferred snapshot catches up to the current text.
  if (snap.source !== currentSource || snap.target !== currentTarget) {
    return { sourceHighlights: null, targetHighlights: null, omittedHighlights: 0 };
  }
  const CAP = WORKSPACE_HIGHLIGHT_CAP;
  const src: EditorHighlight[] = [];
  const tgt: EditorHighlight[] = [];
  let omitted = 0;
  let srcMapper: RawTextMapper | null = null;
  let tgtMapper: RawTextMapper | null = null;
  const pushSrc = (h: EditorHighlight) => {
    if (h.expectedText !== undefined) {
      srcMapper ??= createRawTextMapper(snap.source);
      if (!srcMapper.matchesSpan(h.start, h.end, h.expectedText)) return;
    }
    if (src.length >= CAP) {
      omitted += 1;
      return;
    }
    src.push(h);
  };
  const pushTgt = (h: EditorHighlight) => {
    if (h.expectedText !== undefined) {
      tgtMapper ??= createRawTextMapper(snap.target);
      if (!tgtMapper.matchesSpan(h.start, h.end, h.expectedText)) return;
    }
    if (tgt.length >= CAP) {
      omitted += 1;
      return;
    }
    tgt.push(h);
  };

  function markTerm(f: Pick<Finding, 'verdict' | 'source_span' | 'target_span'>, sourceStart = 0, targetStart = 0) {
    const kind = f.verdict === 'confirmed_conflict' ? 'term-conflict'
      : f.verdict === 'verified_constraint' ? 'term-verified' : 'term-review';
    const shifted = (span: Span, base: number): Span => base ? {
      start: scalarOffset(base + span.start), end: scalarOffset(base + span.end), text: span.text,
    } : span;
    const src = shifted(f.source_span, sourceStart);
    const tgt = f.target_span && shifted(f.target_span, targetStart);
    pushSrc({
      start: src.start, end: src.end, kind, title: src.text, expectedText: src.text,
      ...(kind === 'term-conflict' && tgt ? { targetSpan: tgt } : {}),
    });
    if (tgt) pushTgt({ start: tgt.start, end: tgt.end, kind, title: tgt.text, expectedText: tgt.text });
  }

  if (snap.judged && snap.current && snap.latest && snap.latest.source === snap.source && snap.latest.target === snap.target) {
    for (const f of snap.judged.report.findings) markTerm(f);
  } else if (snap.longDocument) {
    const segs = termSegments(snap.long, { draft: snap.draft, basis: snap.basis, features: snap.reviewFeatures });
    for (const seg of segs) {
      if (seg.state !== 'current' && seg.state !== 'saved') continue;
      for (const f of seg.report.findings) {
        if (!isAmbiguousMention(f)) markTerm(f, seg.source_start, seg.target_start);
      }
    }
  }

  for (const view of snap.layer1) {
    if (!view.result || !view.checkable) continue;
    for (const f of view.result.findings) {
      const label = labels.rules[f.rule_id] ?? f.rule_id;
      if (f.source_span) {
        pushSrc({ start: f.source_span.start, end: f.source_span.end, kind: 'structure', title: label, expectedText: f.source_span.text });
      }
      if (f.target_span) {
        pushTgt({ start: f.target_span.start, end: f.target_span.end, kind: 'structure', title: label, expectedText: f.target_span.text });
      }
    }
  }

  for (const p of snap.placed) {
    if (p.stale) continue;
    const kind = p.id === snap.activeSemanticId ? 'semantic-active' : 'semantic';
    const title = labels.categories[p.issue.category] ?? p.issue.category;
    if (p.live.source_span) {
      pushSrc({ start: p.live.source_span.start, end: p.live.source_span.end, kind, title, expectedText: p.live.source_span.text });
    }
    if (p.live.target_span) {
      pushTgt({ start: p.live.target_span.start, end: p.live.target_span.end, kind, title, expectedText: p.live.target_span.text });
    }
  }

  return { sourceHighlights: src, targetHighlights: tgt, omittedHighlights: omitted };
}

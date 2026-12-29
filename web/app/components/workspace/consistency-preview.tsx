'use client';

import { useEffect, useRef, useState } from 'react';
import { findOfficialTermCollision } from '../../../lib/consistency-lqa';
import { directionOf } from '../../../lib/direction.js';
import type {
  ConsistencyPropagationRequest, ConsistencyPropagationResult, ConsistencyScanResult,
  ConsistencySkippedReason, OfficialTermIndex,
} from '../../../lib/consistency-lqa';
import { isLong } from '../../../lib/long-review';
import { fill, msg } from '../../../lib/messages';
import type { TermbaseEntry } from '../../../lib/termbase';
import type { UiLanguage } from '../../../lib/ui-language';
import type { WorkbenchController, WorkbenchSnapshot } from '../../../lib/workbench-controller';

type Preview = Awaited<ReturnType<WorkbenchController['previewConsistencyFix']>>;

export function ConsistencyPreview({ doc, snapshot, lang, request, official, scan, entries, scanError, pending, reviewDisabled, onRetry, onClose }: {
  doc: WorkbenchController;
  snapshot: WorkbenchSnapshot;
  lang: UiLanguage;
  request: ConsistencyPropagationRequest;
  official: OfficialTermIndex;
  scan: ConsistencyScanResult | null;
  entries: readonly TermbaseEntry[];
  scanError: boolean;
  pending: boolean;
  reviewDisabled: boolean;
  onRetry: () => void;
  onClose: () => void;
}) {
  const c = msg(lang).consistency;
  const title = useRef<HTMLHeadingElement>(null);
  const [initial] = useState({ draft: snapshot.draft,
    epoch: snapshot.documentEpoch, format: snapshot.structuredFormat, official, entries });
  const [preview, setPreview] = useState<Preview | null>(null);
  const [failed, setFailed] = useState(false);
  const [excluded, setExcluded] = useState(new Set<number>());
  const [done, setDone] = useState<{ result: ConsistencyPropagationResult; live: WorkbenchSnapshot } | null>(null);
  const stale = initial.epoch !== snapshot.documentEpoch || initial.format !== snapshot.structuredFormat
    || initial.draft !== snapshot.draft
    || initial.official !== official || initial.entries !== entries || (preview && !preview.current(official));
  useEffect(() => {
    title.current?.focus();
    title.current?.scrollIntoView({ block: 'start' });
  }, [done]);
  useEffect(() => {
    if (!scan || stale || pending || done || preview || scan.truncated) return;
    let active = true;
    // Rejoin the choice to this scan, including after a retry. A mention in
    // prose is not an observation of the spelling the reader wants to fix.
    const issue = request.kind === 'termbase_drift'
      ? scan.termbaseDrifts.find(d => d.entryId === request.entryId)
      : scan.inconsistencies.find(d => d.source === request.source && d.variants.some(v => v.display === request.chosenTarget));
    // A known official spelling suppresses the glossary finding. Count real
    // mentions for that explanation only. A vanished choice stays empty.
    const collision = findOfficialTermCollision({ source: request.source, direction: directionOf(snapshot.draft) }, official);
    const selection = { ...request, segmentIndices: issue?.segmentIndices ?? (collision ? undefined : []) };
    void doc.previewConsistencyFix(selection, official, scan).then(value => {
      if (active) setPreview(value);
    }, () => { if (active) setFailed(true); });
    return () => { active = false; };
  }, [doc, scan, stale, pending, done, preview, request, official, snapshot.draft]);

  const close = <button type="button" className="text-button" onClick={onClose}>{c.close}</button>;
  if (done) {
    const { result, live } = done;
    const n = result.reviewIndices.length;
    const reviewLabel = !isLong(live.draft) ? c.recheckAll : n === 1 ? c.recheckOne : fill(c.recheck, { n });
    const unchanged = live.draft === snapshot.draft && live.history === snapshot.history;
    return <section className="layer-panel term-preview" data-testid="term-applied">
      <h3 ref={title} tabIndex={-1}>{fill(c.done, { n: result.applied })}</h3>
      <p role="status">{scanError ? c.scanFailed : scan?.truncated ? c.scanTruncated
        : scan ? fill(c.remaining, { n: scan.issues.length }) : c.pending}</p>
      <div className="term-actions">
        {unchanged && <button type="button" className="secondary-button" onClick={() => { doc.undo(); onClose(); }}>{c.undo}</button>}
        {unchanged && n > 0 && <button type="button" className="primary-button"
          disabled={reviewDisabled} onClick={() => doc.startTermRun(result.reviewIndices)}>{reviewLabel}</button>}
        {close}
      </div>
    </section>;
  }

  const patches = preview?.plan.patches ?? [];
  const selected = new Set(patches.map(p => p.segmentIndex).filter(i => !excluded.has(i)));
  const counts = new Map<ConsistencySkippedReason, number>();
  for (const { reason } of preview?.plan.skippedSegments ?? []) counts.set(reason, (counts.get(reason) ?? 0) + 1);
  const notes = [...counts].map(([reason, n]) => `${c.reasons[reason]} × ${n}`);
  const collision = preview?.collision;
  // The collision branch never patches, so say why each real hit was skipped: a protected hit must
  // not look like zero hits. Unrelated segments are already filtered out of the plan.
  const collisionNotes = [
    `${c.reasons.official_collision} × ${counts.get('official_collision') ?? 0}`,
    ...((counts.get('protected') ?? 0) > 0 ? [`${c.reasons.protected} × ${counts.get('protected')}`] : []),
  ].join(' · ');
  const warning = !snapshot.draft.source.trim() || !snapshot.draft.target.trim() ? c.empty : stale ? c.stale : scanError || failed ? c.propagateFailed
    : scan?.truncated || preview?.plan.truncated ? c.scanTruncated
    : pending || !preview ? c.pending : '';
  const target = request.kind === 'termbase_drift' ? request.expectedTarget : request.chosenTarget;
  return <section className="layer-panel term-preview" data-testid="term-preview">
    <h3 ref={title} tabIndex={-1}>{fill(c.preview, { source: request.source, target })}</h3>
    {warning ? <p role="status">{warning}</p> : collision
      ? <p role="status" data-skip-reason="official_collision">{collisionNotes} · <a href="#term-track-title">{fill(c.collision, { zh: collision.zh, en: collision.en })}</a></p>
      : <>
        <strong>{fill(c.selected, { n: selected.size, total: patches.length, skip: preview?.plan.skippedSegments.length ?? 0 })}</strong>
        <p className="track-note">{[...notes, c.ignoredNote].join(' · ')}</p>
        {!patches.length && <p>{c.empty}</p>}
        <div className="term-patches">
          {patches.map(p => <label key={p.segmentIndex}>
            <input type="checkbox" checked={selected.has(p.segmentIndex)} onChange={event => {
              const next = new Set(excluded);
              if (event.target.checked) next.delete(p.segmentIndex);
              else next.add(p.segmentIndex);
              setExcluded(next);
            }} />
            <span>{fill(c.jumpSegment, { n: p.segmentIndex + 1 })} · <del>{p.docSpan.text}</del> → <strong>{p.replacement}</strong>
              <small>{p.segment.target}</small>
            </span>
          </label>)}
        </div>
      </>}
    <div className="term-actions">
      <button type="button" className="primary-button" disabled={!!warning || !!collision || !selected.size}
        onClick={() => {
          const result = preview?.apply(selected, official);
          if (result) setDone({ result, live: doc.getSnapshot() });
          else setFailed(true);
        }}>{fill(c.apply, { n: selected.size })}</button>
      <button type="button" className="secondary-button" onClick={onRetry}>{c.retry}</button>
      {close}
    </div>
  </section>;
}

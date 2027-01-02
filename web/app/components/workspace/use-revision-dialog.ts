'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import type { WorkbenchController } from '../../../lib/workbench-controller';
import type { Candidate, Finding, Span } from '../../../lib/workbench-model';
import type { RevisionIntent } from './workspace-dialogs';

export function useRevisionDialog(options: {
  doc: WorkbenchController;
  onRevealTarget: (span: Span) => void;
}) {
  const { doc, onRevealTarget } = options;
  const [revision, setRevision] = useState<RevisionIntent | null>(null);
  const revisionRef = useRef<RevisionIntent | null>(null);
  const revisionDialog = useRef<HTMLDialogElement>(null);
  const fragmentBox = useRef<HTMLTextAreaElement>(null);

  const cancelRevision = useCallback((message = '') => {
    const intent = revisionRef.current;
    revisionRef.current = null;
    setRevision(null);
    revisionDialog.current?.close();
    if (intent?.trigger.isConnected) intent.trigger.focus({ preventScroll: true });
    if (message) doc.setNotice(message);
  }, [doc]);

  const updateRevision = useCallback((intent: RevisionIntent) => {
    revisionRef.current = intent;
    setRevision(intent);
  }, []);

  useEffect(() => {
    if (!revision) return;
    return doc.subscribe(() => {
      const intent = revisionRef.current;
      if (!intent) return;
      const now = doc.getSnapshot();
      if (
        now.draft !== intent.draft
        || now.choices !== intent.choices
        || now.imported !== intent.imported
        || now.reports.at(-1) !== intent.snapshot
        || now.generation !== intent.generation
        || now.inFlight
      ) {
        cancelRevision('revisionStale');
      }
    });
  }, [doc, revision, cancelRevision]);

  useEffect(() => {
    if (revision) {
      if (!revisionDialog.current?.open) {
        revisionDialog.current?.showModal();
        fragmentBox.current?.focus();
      }
    } else {
      revisionDialog.current?.close();
    }
  }, [revision]);

  const openRevision = useCallback((finding: Finding, candidate: Candidate, trigger: HTMLButtonElement) => {
    const now = doc.getSnapshot();
    const latestSnap = now.reports.at(-1) ?? null;
    if (now.inFlight || now.phase === 'loading' || !doc.isRevisionEligible(finding, candidate) || !latestSnap) return;
    updateRevision({
      snapshot: latestSnap,
      generation: now.generation,
      draft: now.draft,
      choices: now.choices,
      imported: now.imported,
      finding,
      candidate,
      trigger,
      fragment: '',
      selected: null,
    });
  }, [doc, updateRevision]);

  const confirmRevision = useCallback(() => {
    const intent = revisionRef.current;
    if (!intent) return;
    const outcome = doc.applyTargetRevision(intent);
    if (outcome.status === 'stale') { cancelRevision(); return; }
    if (outcome.status !== 'applied') return;
    cancelRevision();
    requestAnimationFrame(() => onRevealTarget(outcome.span));
  }, [doc, cancelRevision, onRevealTarget]);

  return {
    revision,
    revisionDialog,
    fragmentBox,
    cancelRevision,
    updateRevision,
    openRevision,
    confirmRevision,
  };
}

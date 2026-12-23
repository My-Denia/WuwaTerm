'use client';

// The translation box and the draft of the segment being written. Only these follow the draft, so a reply arriving
// sentence by sentence repaints nothing else of a long manuscript.
import { forwardRef, type ComponentPropsWithoutRef } from 'react';
import { useWorkbenchSelector } from '../../../lib/use-workbench-selector';
import type { WorkbenchController, WorkbenchSnapshot } from '../../../lib/workbench-controller';
import { EditorSurfaceAdapter, type EditorSurfaceHandle } from '../editor-surface';

// Gone as soon as either text changes: the segment was written, or the user edited.
const selectDraft = ({ segmentDraft: live, draft }: WorkbenchSnapshot) =>
  (live && live.source === draft.source && live.target === draft.target ? live : null);
const selectWriting = ({ translating, run }: WorkbenchSnapshot) =>
  translating || (run.kind === 'translate' && (run.phase === 'running' || run.phase === 'waiting'));

// Not announced: a screen reader gets the checked translation, not every new sentence.
const draftBox = (label: string, text: string) => <div className="stream-skeleton-row segment-draft" aria-hidden="true" data-testid="segment-draft">
  <span className="streaming-preview-tag">{label}</span>{text}
</div>;

type Props = ComponentPropsWithoutRef<typeof EditorSurfaceAdapter> & { doc: WorkbenchController; draftLabel: string };

export const TargetEditor = forwardRef<EditorSurfaceHandle, Props>(function TargetEditor({ doc, draftLabel, ...props }, ref) {
  const live = useWorkbenchSelector(doc, selectDraft);
  const shown = live && live.at !== null ? live : null;
  const following = useWorkbenchSelector(doc, selectWriting);
  // The native box cannot hold a second text, so there the draft lies over it and clicks reach the box underneath.
  return <div className={props.enhanced ? 'draft-slot' : 'draft-stack'}>
    <EditorSurfaceAdapter ref={ref} {...props} placeholder={shown ? '' : props.placeholder} draft={shown} draftLabel={draftLabel} following={following} />
    {!props.enhanced && shown && draftBox(draftLabel, shown.text)}
  </div>;
});

/** For the streaming card: the draft of a box that already holds an older translation. */
export function CardDraft({ doc, label }: { doc: WorkbenchController; label: string }) {
  const live = useWorkbenchSelector(doc, selectDraft);
  return live && live.at === null ? draftBox(label, live.text) : null;
}

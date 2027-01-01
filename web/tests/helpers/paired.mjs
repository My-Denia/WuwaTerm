import { planOf, project } from '../../lib/draft-ownership.ts';
import { openSession } from '../../lib/ownership.ts';
import { memorySlots } from '../../lib/tm-segment.ts';

/** A trusted file with imported links. Unknown pastes and hand-paired units use the editor instead. */
export function paired(draft) {
  const pairs = planOf(draft).proposed;
  if (pairs.length) project(draft, openSession(draft.source, draft.target, { alignments: pairs }));
  return draft;
}

/** Deliver each unit separately when a test needs independent machine answers. */
export async function translateSeparately(doc) {
  for (const unit of memorySlots(doc.getSnapshot().draft)) await doc.translatePair(unit);
}

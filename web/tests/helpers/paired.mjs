import { documentOf, planOf, setDocument } from '../../lib/draft-ownership.ts';
import { realign } from '../../lib/ownership.ts';

/** Test setup for an explicitly aligned manuscript. Tests of an unknown import must leave it unpaired. */
export function paired(draft) {
  const pairs = planOf(draft).proposed;
  if (pairs.length) setDocument(draft, realign(documentOf(draft), pairs, 'confirm'));
  return draft;
}

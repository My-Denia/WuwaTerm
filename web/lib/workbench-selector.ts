// Pure, React-free shallow equality comparator and narrow selectors for fine-grained workbench subscriptions.
import type { WorkbenchSnapshot } from './workbench-controller.ts';
import { directionOf } from './direction.ts';

export function shallowEqual<T>(a: T, b: T): boolean {
  if (Object.is(a, b)) return true;
  if (typeof a !== 'object' || a === null || typeof b !== 'object' || b === null) return false;
  if (Array.isArray(a) || Array.isArray(b)) {
    if (!Array.isArray(a) || !Array.isArray(b) || a.length !== b.length) return false;
    for (let i = 0; i < a.length; i += 1) {
      if (!Object.is(a[i], b[i])) return false;
    }
    return true;
  }
  const objA = a as Record<string, unknown>;
  const objB = b as Record<string, unknown>;
  const keysA = Object.keys(objA);
  const keysB = Object.keys(objB);
  if (keysA.length !== keysB.length) return false;
  for (let i = 0; i < keysA.length; i += 1) {
    const key = keysA[i]!;
    if (!Object.prototype.hasOwnProperty.call(objB, key) || !Object.is(objA[key], objB[key])) {
      return false;
    }
  }
  return true;
}

/**
 * Narrow inspector state slice that intentionally omits raw `draft.source`/`draft.target` text,
 * text revisions, undo/redo stacks, and quick-translation ephemeral fields so keystrokes never
 * trigger synchronous inspector re-renders when review/inspector state did not change.
 */
export function selectInspectorState(s: WorkbenchSnapshot) {
  return {
    choices: s.choices,
    semantic: s.semantic,
    structure: s.structure,
    targetedReview: s.targetedReview,
    basis: s.basis,
    phase: s.phase,
    inFlight: s.inFlight,
    translating: s.translating,
    tmPreparing: s.tmPreparing,
    run: s.run,
    pairTranslating: s.pairTranslating,
    resetSignal: s.resetSignal,
    entityProfiles: s.entityProfiles,
    capabilities: s.capabilities,
    structuredFormat: s.structuredFormat,
    subtitleQa: s.subtitleQa,
    subtitleQaPresetChoice: s.subtitleQaPresetChoice,
    documentEpoch: s.documentEpoch,
    paragraphProtection: s.paragraphProtection,
    segmentPromptReferences: s.segmentPromptReferences,
    direction: directionOf(s.draft),
    alignments: s.draft.alignments,
  };
}

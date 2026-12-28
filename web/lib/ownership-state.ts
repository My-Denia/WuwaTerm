// A v8 container may carry any historical translation_state. Only the
// shared reader migrates one. Each file written now uses occurrence ids.
import { Document, type Ref } from './ownership.ts';

export const STATE_VERSION = 3;
type Span = [number, number];
export type TranslationState = {
  version: typeof STATE_VERSION;
  document: string;
  digest: string;
  flags: number;
  units: {
    s: Span; t: Span | null;
    record: {
      id: string; origin: 'machine' | 'hand' | 'memory' | 'imported' | 'pending' | 'ready' | 'doubt' | 'omitted';
      refs?: Ref[]; draft?: string; before?: string; group?: string;
    };
  }[];
  orphans: Span[];
};

export function encodeState(doc: Document, draft = true, manual: readonly { start: number; end: number }[] = []) {
  return doc.query<TranslationState>({ op: 'save', draft, manual: manual.map(({ start, end }) => [start, end]) });
}

export function decodeState(value: unknown, source: string, target: string) {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null;
  try {
    return Document.open(source, target, { state: value });
  } catch {
    return null;
  }
}

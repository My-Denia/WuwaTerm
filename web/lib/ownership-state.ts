// A v8 container may carry any historical translation_state. Only the
// shared reader migrates one. Each file written now uses occurrence ids.
import { STATE_VERSION } from './editor-kernel.js';
import { Document, type Ref } from './ownership.ts';

export { STATE_VERSION };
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
      confirmed?: 'zh-en' | 'en-zh';
      refs?: Ref[]; draft?: string; before?: string;
    };
  }[];
  orphans: Span[];
};

export function encodeState(doc: Document, draft = true) {
  return JSON.parse(doc.session.saveStateJson(draft)) as TranslationState;
}

export function decodeState(value: unknown, source: string, target: string) {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null;
  try {
    return Document.open(source, target, { state: value });
  } catch {
    return null;
  }
}

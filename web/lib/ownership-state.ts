// A v8 container may carry any historical translation_state. Only the
// shared reader migrates one. Each file written now uses occurrence ids.
import { STATE_VERSION } from './editor-kernel.js';
import { openSession, type ManuscriptSessionHandle, type Ref } from './ownership.ts';
import type { ManuscriptFormatEnvelope } from './wasm/index.mjs';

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

export function encodeState(session: ManuscriptSessionHandle, draft = true) {
  return JSON.parse(session.saveStateJson(draft)) as TranslationState;
}

export function decodeState(value: unknown, source: string, target: string, formatEnvelope?: ManuscriptFormatEnvelope | null) {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return null;
  try {
    const session = openSession(source, target, { state: value, format_envelope: formatEnvelope });
    // Legacy workfile migration restores protection before normalizing line endings.
    return Object.assign(session, {
      change(command: Parameters<ManuscriptSessionHandle['request']>[0]) {
        session.request(command);
        return session;
      },
    });
  } catch {
    return null;
  }
}

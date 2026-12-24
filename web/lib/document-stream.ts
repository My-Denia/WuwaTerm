// One request to the document translation route: one unit, read to its end. Only a `segment` may be written into the
// manuscript; a draft is a preview. A refusal or a failure comes back in the shape a refused plain request has.
import { decodeDocumentFrame } from './document-wire.js';
import { FRAME_SEPARATOR } from './sse-frame.js';
import { NetworkError } from './workbench-transport.ts';

export const DOCUMENT_ROUTE = '/api/documents/translations';

export type DocumentSegment = {
  start: number;
  end: number;
  core_start: number;
  core_end: number;
  text: string;
  kind: 'noop' | 'exact' | 'fuzzy' | 'llm' | 'dictionary_fallback';
  dictionary_miss: boolean;
  prompt_references?: unknown;
};

export type DocumentUnit = { start: number; end: number; core_start: number; core_end: number };

export type DocumentStart = { request_id: string; direction: 'en' | 'zh'; units: number; remaining: number };

export type DocumentOutcome =
  | { ok: true; start: DocumentStart; segment: DocumentSegment | null }
  | { ok: false; response: Response; body: Record<string, unknown> | null };

type StreamPost = (path: string, body: object, options?: { signal?: AbortSignal }) => Promise<Response>;

/** A failure named as the plain translation route named it, so one table of messages and retry rules serves both. */
function refused(code: string, retryAfter: number | undefined, requestId: string): DocumentOutcome {
  const limited = code === 'rate_limited';
  const response = new Response(null, {
    status: limited ? 429 : 502,
    headers: limited && retryAfter !== undefined ? { 'retry-after': String(Math.ceil(retryAfter)) } : {},
  });
  const reason = limited ? 'upstream_rate_limited' : code === 'internal' ? 'upstream_unavailable' : code;
  return { ok: false, response, body: { reason, ...(requestId && requestId !== 'proxy' ? { request_id: requestId } : {}) } };
}

export async function translateUnit(
  streamPost: StreamPost,
  body: object,
  signal: AbortSignal,
  on: { start?: (event: DocumentStart) => void; unit?: (unit: DocumentUnit) => void; draft?: (text: string) => void } = {},
): Promise<DocumentOutcome> {
  const response = await streamPost(DOCUMENT_ROUTE, body, { signal });
  if (!response.ok || !(response.headers.get('content-type') ?? '').startsWith('text/event-stream') || !response.body) {
    const value = await response.json().catch(() => null) as Record<string, unknown> | null;
    return { ok: false, response, body: value };
  }
  const reader = response.body.getReader();
  const cancel = () => { void reader.cancel().catch(() => {}); };
  signal.addEventListener('abort', cancel, { once: true });
  const decoder = new TextDecoder();
  let buffer = '';
  let start: DocumentStart | null = null;
  let segment: DocumentSegment | null = null;
  let outcome: DocumentOutcome | null = null;

  const read = (block: string) => {
    const { eventName, value } = decodeDocumentFrame(block) as { eventName: string; value: Record<string, unknown> };
    if (eventName === 'start') {
      start = value as DocumentStart;
      on.start?.(start);
    } else if (eventName === 'error' && !segment) {
      // Also before `start`: the proxy reports a stream that failed before Core said anything.
      outcome = refused(value.code as string, value.retry_after as number | undefined, value.request_id as string);
    } else if (!start) {
      if (eventName) throw new Error('document stream began without start');
    } else if (eventName === 'unit') on.unit?.(value as unknown as DocumentUnit);
    else if (eventName === 'draft') on.draft?.(value.text as string);
    else if (eventName === 'segment') segment = value as unknown as DocumentSegment;
    else if (eventName === 'complete') {
      if (segment || value.status === 'done') outcome = { ok: true, start, segment };
      else {
        outcome = refused(value.reason === 'rate_limited' ? 'rate_limited' : 'internal',
          value.retry_after as number | undefined, start.request_id);
      }
    } else if (eventName === 'error') outcome = { ok: true, start: start!, segment };
  };

  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (signal.aborted) throw new DOMException('Aborted', 'AbortError');
      buffer += done ? decoder.decode() : decoder.decode(value, { stream: true });
      for (let match = FRAME_SEPARATOR.exec(buffer); match && !outcome; match = FRAME_SEPARATOR.exec(buffer)) {
        const block = buffer.slice(0, match.index);
        buffer = buffer.slice(match.index + match[0].length);
        if (block.trim()) read(block);
      }
      if (done && !outcome && buffer.trim()) read(buffer);
      if (outcome || done) break;
    }
  } catch (cause) {
    if (signal.aborted) throw cause;
    // A segment that arrived is whole and paid for, whatever happens to the connection after it.
    if (!segment) throw cause instanceof TypeError ? new NetworkError(cause.message, { cause }) : cause;
  } finally {
    signal.removeEventListener('abort', cancel);
    cancel();
  }
  if (outcome) return outcome;
  if (segment) return { ok: true, start: start!, segment };
  throw new Error('document stream ended early');
}

/** Unchecked text of the segment being translated. It is shown at `at` (a scalar offset of the translation) only while
 * both texts read as when the request left, and is never part of the document, its history or anything saved. */
export type SegmentDraft = { source: string; target: string; at: number; text: string };

/** Publishes the draft of one request; `clear` removes it unless a later request has published its own. */
export function draftSlot(host: {
  getState(): { draft: { source: string; target: string }; segmentDraft: SegmentDraft | null };
  setState(update: { segmentDraft: SegmentDraft | null }): void;
}, at: number) {
  const { source, target } = host.getState().draft;
  let mine: SegmentDraft | null = null;
  return {
    write(text: string): void {
      mine = { source, target, at, text };
      host.setState({ segmentDraft: mine });
    },
    clear(): void {
      if (mine && host.getState().segmentDraft === mine) host.setState({ segmentDraft: null });
    },
  };
}

// One request to the document translation route: reads one or more units in order until completion, failure, or caller stop.
// Only a `segment` may be written into the manuscript; a draft is a preview. A refusal or a failure comes back in the shape
// a refused plain request has.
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
  | {
    ok: true;
    start: DocumentStart;
    segment: DocumentSegment | null;
    delivered: number;
    status: 'done' | 'partial' | 'stopped';
    reason?: string;
    retryAfter?: number;
  }
  | { ok: false; response: Response; body: Record<string, unknown> | null; delivered: number };

type StreamPost = (path: string, body: object, options?: { signal?: AbortSignal }) => Promise<Response>;

/** A failure named as the plain translation route named it, so one table of messages and retry rules serves both. */
function refused(code: string, retryAfter: number | undefined, requestId: string, delivered: number): DocumentOutcome {
  const limited = code === 'rate_limited';
  const response = new Response(null, {
    status: limited ? 429 : 502,
    headers: limited && retryAfter !== undefined ? { 'retry-after': String(Math.ceil(retryAfter)) } : {},
  });
  const reason = limited ? 'upstream_rate_limited' : code === 'internal' ? 'upstream_unavailable' : code;
  return {
    ok: false,
    response,
    body: { reason, ...(requestId && requestId !== 'proxy' ? { request_id: requestId } : {}) },
    delivered,
  };
}

export async function translateDocument(
  streamPost: StreamPost,
  body: object,
  signal: AbortSignal,
  on: {
    start?: (event: DocumentStart) => void;
    unit?: (unit: DocumentUnit) => void | boolean;
    draft?: (text: string) => void;
    segment?: (segment: DocumentSegment, start: DocumentStart) => void | boolean | Promise<void | boolean>;
  } = {},
): Promise<DocumentOutcome> {
  if (signal.aborted) throw new DOMException('Aborted', 'AbortError');
  const streamAbort = new AbortController();
  let reader: ReadableStreamDefaultReader<Uint8Array> | null = null;
  const cancel = () => {
    streamAbort.abort();
    void reader?.cancel().catch(() => {});
  };
  const onAbort = () => {
    streamAbort.abort(signal.reason);
    void reader?.cancel().catch(() => {});
  };
  signal.addEventListener('abort', onAbort, { once: true });
  let start: DocumentStart | null = null;
  let segment: DocumentSegment | null = null;
  let delivered = 0;
  let outcome: DocumentOutcome | null = null;

  const read = async (block: string) => {
    const { eventName, value } = decodeDocumentFrame(block) as { eventName: string; value: Record<string, unknown> };
    if (eventName === 'start') {
      start = value as DocumentStart;
      on.start?.(start);
    } else if (eventName === 'error') {
      outcome = refused(value.code as string, value.retry_after as number | undefined, value.request_id as string, delivered);
    } else if (!start) {
      if (eventName) throw new Error('document stream began without start');
    } else if (eventName === 'unit') {
      if (on.unit?.(value as unknown as DocumentUnit) === false) {
        outcome = { ok: true, start, segment, delivered, status: 'stopped' };
      }
    } else if (eventName === 'draft') {
      on.draft?.(value.text as string);
    } else if (eventName === 'segment') {
      const next = value as unknown as DocumentSegment;
      segment = next;
      delivered += 1;
      const keep = await on.segment?.(next, start);
      if (signal.aborted) throw new DOMException('Aborted', 'AbortError');
      if (keep === false) outcome = { ok: true, start, segment, delivered, status: 'stopped' };
    } else if (eventName === 'complete') {
      const status = value.status as 'done' | 'partial';
      const reason = typeof value.reason === 'string' ? value.reason : undefined;
      const retryAfter = typeof value.retry_after === 'number' ? value.retry_after : undefined;
      if (reason === 'rate_limited') {
        outcome = refused('rate_limited', retryAfter, start.request_id, delivered);
      } else if (delivered > 0 || status === 'done') {
        outcome = { ok: true, start, segment, delivered, status, reason, retryAfter };
      } else {
        outcome = refused('internal', retryAfter, start.request_id, delivered);
      }
    }
  };

  try {
    const response = await streamPost(DOCUMENT_ROUTE, body, { signal: streamAbort.signal });
    if (!response.ok || !(response.headers.get('content-type') ?? '').startsWith('text/event-stream') || !response.body) {
      const value = await response.json().catch(() => null) as Record<string, unknown> | null;
      return { ok: false, response, body: value, delivered: 0 };
    }
    reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';
    for (;;) {
      const { done, value } = await reader.read();
      if (signal.aborted) throw new DOMException('Aborted', 'AbortError');
      buffer += done ? decoder.decode() : decoder.decode(value, { stream: true });
      for (let match = FRAME_SEPARATOR.exec(buffer); match && !outcome; match = FRAME_SEPARATOR.exec(buffer)) {
        const block = buffer.slice(0, match.index);
        buffer = buffer.slice(match.index + match[0].length);
        if (block.trim()) await read(block);
      }
      if (done && !outcome && buffer.trim()) await read(buffer);
      if (outcome || done) break;
    }
  } catch (cause) {
    if (signal.aborted) throw cause;
    throw cause instanceof TypeError ? new NetworkError(cause.message, { cause }) : cause;
  } finally {
    signal.removeEventListener('abort', onAbort);
    cancel();
  }
  if (outcome) return outcome;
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

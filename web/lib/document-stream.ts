// One request to the document translation route: reads one or more units in order until completion, failure, or caller stop.
// Only a `segment` may be written into the manuscript; a draft is a preview. A refusal or a failure comes back in the shape
// a refused plain request has.
import { decodeDocumentFrame } from './document-wire.js';
import { FRAME_SEPARATOR } from './sse-frame.js';
import type { Delivery } from './translation-number.ts';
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

/** The stream ended without a last event: the Site or the connection went away. */
export class StreamCutError extends Error {}

type StreamPost = (path: string, body: object, options?: { signal?: AbortSignal; run?: string }) => Promise<Response>;

/** A failure named as the plain translation route named it, so one table of messages and retry rules serves both. */
function refused(code: string, retryAfter: number | undefined, requestId: string, detail?: string | null): DocumentOutcome {
  const limited = code === 'rate_limited';
  const response = new Response(null, {
    status: limited ? 429 : 502,
    headers: limited && retryAfter !== undefined ? { 'retry-after': String(Math.ceil(retryAfter)) } : {},
  });
  const reason = limited ? 'upstream_rate_limited' : code === 'internal' ? 'upstream_unavailable' : code;
  return {
    ok: false,
    response,
    body: {
      reason,
      ...(requestId && requestId !== 'proxy' ? { request_id: requestId } : {}),
      ...(typeof detail === 'string' && detail ? { detail } : {}),
    },
  };
}

export async function translateDocument(
  streamPost: StreamPost,
  body: object,
  signal: AbortSignal,
  on: {
    start?: (event: DocumentStart) => void;
    usage?: (calls: number) => void;
    unit?: (unit: DocumentUnit) => void | boolean | 'pause';
    draft?: (text: string) => void;
    segment?: (segment: DocumentSegment, start: DocumentStart) => void | boolean | 'pause' | Promise<void | boolean | 'pause'>;
  } = {},
  delivery?: Delivery,
): Promise<DocumentOutcome> {
  if (signal.aborted) throw new DOMException('Aborted', 'AbortError');
  const streamAbort = new AbortController();
  let reader: ReadableStreamDefaultReader<Uint8Array> | null = null;
  const stop = (reason?: unknown) => {
    streamAbort.abort(reason);
    void reader?.cancel().catch(() => {});
  };
  const onAbort = () => stop(signal.reason);
  signal.addEventListener('abort', onAbort, { once: true });
  let start: DocumentStart | null = null;
  let segment: DocumentSegment | null = null;
  let outcome: DocumentOutcome | null = null;
  let draining = false;

  const read = async (block: string) => {
    const { eventName, value } = decodeDocumentFrame(block) as { eventName: string; value: Record<string, unknown> };
    if (eventName === 'complete' || eventName === 'error') {
      on.usage?.((value.usage as { model_calls: number }).model_calls);
    }
    if (eventName === 'start') {
      start = value as DocumentStart;
      on.start?.(start);
    } else if (eventName === 'error') {
      outcome = !on.segment && segment
        ? { ok: true, start: start!, segment }
        : refused(
          value.code as string,
          value.retry_after as number | undefined,
          value.request_id as string,
          value.detail as string | null | undefined,
        );
    } else if (!start) {
      if (eventName) throw new Error('document stream began without start');
    } else if (eventName === 'unit') {
      if (draining) return;
      const keep = on.unit?.(value as unknown as DocumentUnit);
      if (keep === false) {
        stop();
        outcome = { ok: true, start, segment };
      } else if (keep === 'pause') {
        draining = true;
      }
    } else if (eventName === 'draft') {
      if (!draining) on.draft?.(value.text as string);
    } else if (eventName === 'segment') {
      segment = value as unknown as DocumentSegment;
      const keep = await on.segment?.(segment, start);
      if (signal.aborted) throw new DOMException('Aborted', 'AbortError');
      if (keep === false) {
        stop();
        outcome = { ok: true, start, segment };
      } else if (keep === 'pause') {
        draining = true;
      }
    } else if (eventName === 'complete') {
      if (value.reason === 'rate_limited') {
        outcome = refused('rate_limited', value.retry_after as number | undefined, start.request_id);
      } else if (segment || value.status === 'done') {
        outcome = { ok: true, start, segment };
      } else {
        outcome = refused('internal', value.retry_after as number | undefined, start.request_id);
      }
    }
  };

  try {
    const response = await streamPost(DOCUMENT_ROUTE, body, { signal: streamAbort.signal, run: delivery?.number });
    if (!response.ok || !(response.headers.get('content-type') ?? '').startsWith('text/event-stream') || !response.body) {
      const value = await response.json().catch(() => null) as Record<string, unknown> | null;
      // A proxy timeout, broken gateway or unclassified outage may be the
      // only thing the browser sees after a successful site-side charge.
      if (typeof value?.reason === 'string' && (
        (response.status >= 400 && response.status < 500)
        || (response.status === 503 && !value.reason.startsWith('upstream_'))
      )) delivery?.declined();
      return { ok: false, response, body: value };
    }
    reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';
    let pendingRead: ReturnType<NonNullable<typeof reader>['read']> | null = null;
    for (;;) {
      // Only a read that fails is the network's failure. A TypeError thrown while handling an event is a fault of the page.
      pendingRead ??= reader.read().catch(cause => {
        throw cause instanceof TypeError ? new NetworkError(cause.message, { cause }) : cause;
      });
      if (draining) {
        let timer: ReturnType<typeof setTimeout> | undefined;
        const ready = await Promise.race([pendingRead, new Promise<null>(r => { timer = setTimeout(() => r(null), 0); })]);
        clearTimeout(timer);
        if (ready === null) { stop(); break; }
      }
      const { done, value } = await pendingRead;
      pendingRead = null;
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
    if (!on.segment && segment) return { ok: true, start: start!, segment };
    throw cause;
  } finally {
    signal.removeEventListener('abort', onAbort);
    void reader?.cancel().catch(() => {});
  }
  if (outcome) return outcome;
  if (draining && start) return { ok: true, start, segment };
  if (!on.segment && segment) return { ok: true, start: start!, segment };
  throw new StreamCutError('document stream ended early');
}

/** Unchecked text of the segment being translated. It is shown at `at` (a scalar offset of the translation) only while
 * both texts read as when the request left, and is never part of the document, its history or anything saved. */
export type SegmentDraft = { documentEpoch: number; sourceRevision: number; targetRevision: number; at: number; text: string };

/** Publishes the draft of one request; `clear` removes it unless a later request has published its own. */
export function draftSlot(host: {
  getState(): { documentEpoch: number; sourceRevision: number; targetRevision: number; segmentDraft: SegmentDraft | null };
  setState(update: { segmentDraft: SegmentDraft | null }): void;
}, at: number) {
  const { documentEpoch, sourceRevision, targetRevision } = host.getState();
  let mine: SegmentDraft | null = null;
  return {
    write(text: string): void {
      mine = { documentEpoch, sourceRevision, targetRevision, at, text };
      host.setState({ segmentDraft: mine });
    },
    clear(): void {
      if (mine && host.getState().segmentDraft === mine) host.setState({ segmentDraft: null });
    },
  };
}

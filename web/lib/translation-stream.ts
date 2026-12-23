// Client-side SSE parser and progressive preview assembler for `translation-stream-v1`.
// Handles arbitrary chunk splits, multi-byte UTF-8 boundaries, `: keepalive` comments,
// zero-length protected segment spans (`0 <= start <= end`), and AbortSignal cancellation.

import { decodeStreamFrame, FRAME_SEPARATOR, TranslationStreamParseError } from './translation-frame.js';
import {
  validTranslationStreamErrorEvent,
} from './knowledge-inspect.js';
import { NetworkError } from './workbench-transport.ts';

export type TranslationStreamSpan = {
  index: number;
  start: number;
  end: number;
};

export type TranslationStreamStartEvent = {
  type: 'start';
  request_id: string;
  protocol_version: 1;
  direction: 'en' | 'zh';
  total_segments: number;
  segments: TranslationStreamSpan[];
};

export type TranslationStreamDraftEvent = {
  type: 'draft';
  index: number;
  start: number;
  end: number;
  text: string;
};

export type TranslationStreamSegmentEvent = {
  type: 'segment';
  index: number;
  start: number;
  end: number;
  text: string;
  kind: 'noop' | 'exact' | 'fuzzy' | 'llm' | 'dictionary_fallback';
  dictionary_miss: boolean;
  preview: true;
};

export type TranslationStreamProgressEvent = {
  type: 'progress';
  completed_segments: number;
  total_segments: number;
  stage: string;
};

export type TranslationStreamCompleteEvent = {
  type: 'complete';
  kind: 'noop' | 'exact' | 'fuzzy' | 'llm' | 'dictionary_fallback';
  text: string;
  direction: 'en' | 'zh';
  dictionary_miss: boolean;
  request_id: string;
  protected_used?: boolean;
  translated_segments?: string[];
  visible_segments?: string[];
  prompt_references?: unknown;
};

export type TranslationStreamErrorEvent = {
  type: 'error';
  request_id: string;
  code: string;
  message: string;
  completed_segments: number;
  retryable: boolean;
};

export type TranslationStreamEvent =
  | TranslationStreamStartEvent
  | TranslationStreamDraftEvent
  | TranslationStreamSegmentEvent
  | TranslationStreamProgressEvent
  | TranslationStreamCompleteEvent
  | TranslationStreamErrorEvent;

export { TranslationStreamParseError };

function validCompletePayload(value: unknown): value is Omit<TranslationStreamCompleteEvent, 'type'> {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return false;
  const v = value as Record<string, unknown>;
  return (
    typeof v.text === 'string'
    && (v.direction === 'en' || v.direction === 'zh')
    && typeof v.dictionary_miss === 'boolean'
    && typeof v.request_id === 'string' && v.request_id.trim().length > 0
    && (v.kind === 'noop' || v.kind === 'exact' || v.kind === 'fuzzy' || v.kind === 'llm' || v.kind === 'dictionary_fallback')
  );
}

function parseEventBlock(rawBlock: string): TranslationStreamEvent | null {
  const { eventName, parsed } = decodeStreamFrame(rawBlock);
  if (!eventName) return null;
  if (eventName === 'complete') {
    if (!validCompletePayload(parsed)) {
      throw new TranslationStreamParseError('invalid_complete', 'Invalid translation stream complete event');
    }
    return { ...parsed, type: 'complete' };
  }
  if (eventName === 'error') {
    if (!validTranslationStreamErrorEvent(parsed)) {
      throw new TranslationStreamParseError('invalid_error', 'Invalid translation stream error event');
    }
    return { ...(parsed as Omit<TranslationStreamErrorEvent, 'type'>), type: 'error' };
  }
  // Nonterminal payloads are already cut to their wire fields and validated.
  return { ...parsed, type: eventName };
}

export type TranslationStreamParser = {
  push(chunk: Uint8Array): void;
  finish(): void;
};

/**
 * Stateful incremental SSE parser that handles arbitrary byte chunk splits and multi-byte UTF-8.
 */
export function createTranslationStreamParser(
  onEvent: (event: TranslationStreamEvent) => void,
): TranslationStreamParser {
  const decoder = new TextDecoder('utf-8', { fatal: false });
  let buffer = '';

  const drain = () => {
    while (true) {
      const sep = FRAME_SEPARATOR.exec(buffer);
      if (!sep) break;
      const rawBlock = buffer.slice(0, sep.index);
      buffer = buffer.slice(sep.index + sep[0].length);
      if (!rawBlock.trim()) continue;
      const event = parseEventBlock(rawBlock);
      if (event) onEvent(event);
    }
  };

  return {
    push(chunk: Uint8Array) {
      buffer += decoder.decode(chunk, { stream: true });
      drain();
    },
    finish() {
      buffer += decoder.decode();
      drain();
      const trailing = buffer.trim();
      buffer = '';
      if (trailing) {
        const event = parseEventBlock(trailing);
        if (event) onEvent(event);
      }
    },
  };
}

/**
 * Stream and parse a `text/event-stream` Response, respecting AbortSignal cancellation immediately.
 */
export async function consumeTranslationStream(
  response: Response,
  options: {
    signal?: AbortSignal;
    onEvent: (event: TranslationStreamEvent) => void;
  },
): Promise<{ sawComplete: boolean; sawError: boolean }> {
  if (!response.body) {
    throw new TranslationStreamParseError('empty_body', 'Streaming response has no body');
  }
  const reader = response.body.getReader();
  let sawComplete = false;
  let sawError = false;
  const parser = createTranslationStreamParser(event => {
    if (event.type === 'complete') sawComplete = true;
    if (event.type === 'error') sawError = true;
    options.onEvent(event);
  });

  const onAbort = () => {
    try {
      const p = reader.cancel();
      p?.catch?.(() => {});
    } catch {
      // Ignore cancel errors.
    }
  };
  if (options.signal) {
    if (options.signal.aborted) {
      onAbort();
      throw new DOMException('Aborted', 'AbortError');
    }
    options.signal.addEventListener('abort', onAbort, { once: true });
  }

  try {
    while (true) {
      if (options.signal?.aborted) {
        throw new DOMException('Aborted', 'AbortError');
      }
      const { done, value } = await reader.read();
      if (options.signal?.aborted) {
        throw new DOMException('Aborted', 'AbortError');
      }
      if (done) {
        parser.finish();
        break;
      }
      if (value && value.byteLength > 0) {
        parser.push(value);
      }
    }
  } finally {
    if (options.signal) {
      options.signal.removeEventListener('abort', onAbort);
    }
    try {
      reader.releaseLock();
    } catch {
      // Lock may already be released.
    }
  }
  return { sawComplete, sawError };
}

/**
 * The caller supplies the same index-ordered segments it publishes to the UI.
 * Preserves inter-segment source separators when spans have gaps, and handles zero-length spans cleanly.
 */
export function assembleStreamPreview(
  ordered: readonly TranslationStreamSegmentEvent[],
  source?: string,
): string {
  let out = '';
  let sourceChars: string[] | null = null;
  for (let i = 0; i < ordered.length; i += 1) {
    const seg = ordered[i]!;
    if (i > 0) {
      const prev = ordered[i - 1]!;
      if (source && seg.start > prev.end) {
        sourceChars ??= Array.from(source);
        const gap = sourceChars.slice(prev.end, seg.start).join('');
        if (gap && !out.endsWith(gap)) {
          out += gap;
        }
      }
    }
    out += seg.text;
  }
  return out;
}

/** Whether a refused stream request cost nothing, so the plain route may be asked instead: the Site's own refusal comes
 * before admission, and so does a server without this route. Any other refusal is the answer; asking again charges again. */
export const streamUnspent = (status: number, reason: unknown): boolean =>
  reason === 'translation_stream_unavailable' || (!reason && (status === 404 || status === 405));

/**
 * One translation over the stream, answered like the plain request so the caller reads both alike; `onDraft` gets the
 * unchecked text while the model writes. Null when there is no stream to read and nothing was spent.
 */
export async function translateOverStream(
  streamPost: (path: string, body: object, options?: { signal?: AbortSignal }) => Promise<Response>,
  body: object,
  signal: AbortSignal,
  onDraft: (text: string) => void,
): Promise<{ response: Response; value: unknown } | null> {
  const response = await streamPost('/api/translations/stream', body, { signal });
  if (!response.ok || !(response.headers.get('content-type') ?? '').startsWith('text/event-stream')) {
    const value = await response.json().catch(() => null) as { reason?: unknown } | null;
    return streamUnspent(response.status, value?.reason) ? null : { response, value };
  }
  const end: { complete?: TranslationStreamCompleteEvent; error?: TranslationStreamErrorEvent } = {};
  await consumeTranslationStream(response, {
    signal,
    onEvent: event => {
      if (event.type === 'draft') onDraft(event.text);
      else if (event.type === 'complete') end.complete = event;
      else if (event.type === 'error') end.error = event;
    },
  }).catch((cause: unknown) => {
    // With the outcome already in, the translation is whole and paid for (or the refusal is known).
    if (end.complete || end.error) return;
    // A connection lost while reading is reported like one lost while asking.
    throw cause instanceof TypeError ? new NetworkError(cause.message, { cause }) : cause;
  });
  if (end.complete) return { response, value: end.complete };
  if (!end.error) throw new TranslationStreamParseError('stream_incomplete', 'Translation stream ended early');
  // The stream had already answered 200, so its failure takes the shape and the reason names of a refused plain request.
  const { code, request_id: id } = end.error;
  const reason = code === 'rate_limited' ? 'upstream_rate_limited' : code === 'internal' ? 'upstream_unavailable' : code;
  return { response: new Response(null, { status: 502 }), value: { reason, ...(id === 'proxy' ? {} : { request_id: id }) } };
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

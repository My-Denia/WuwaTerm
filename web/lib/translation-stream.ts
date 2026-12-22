// Client-side SSE parser and progressive preview assembler for `translation-stream-v1`.
// Handles arbitrary chunk splits, multi-byte UTF-8 boundaries, `: keepalive` comments,
// zero-length protected segment spans (`0 <= start <= end`), and AbortSignal cancellation.

import { decodeStreamFrame, FRAME_SEPARATOR, TranslationStreamParseError } from './translation-frame.js';
import {
  projectTranslationStreamErrorEvent,
  validTranslationStreamErrorEvent,
} from './knowledge-inspect.js';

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
    return {
      type: 'error',
      ...(projectTranslationStreamErrorEvent(parsed as Record<string, unknown>) as Omit<TranslationStreamErrorEvent, 'type'>),
    };
  }
  // Nonterminal payloads have already passed exact-key validation.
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

// Client-side SSE parser and progressive preview assembler for `translation-stream-v1`.
// Handles arbitrary chunk splits, multi-byte UTF-8 boundaries, `: keepalive` comments,
// zero-length protected segment spans (`0 <= start <= end`), and AbortSignal cancellation.

import {
  projectTranslationStreamErrorEvent,
  projectTranslationStreamProgressEvent,
  projectTranslationStreamSegmentEvent,
  projectTranslationStreamStartEvent,
  validTranslationStreamErrorEvent,
  validTranslationStreamProgressEvent,
  validTranslationStreamSegmentEvent,
  validTranslationStreamStartEvent,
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

export class TranslationStreamParseError extends Error {
  readonly code: string;
  constructor(code: string, message: string) {
    super(message);
    this.name = 'TranslationStreamParseError';
    this.code = code;
  }
}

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
  const lines = rawBlock.split(/\r\n|\n|\r/u);
  let eventName = '';
  const dataLines: string[] = [];
  for (const line of lines) {
    if (!line || line.startsWith(':')) continue;
    const colon = line.indexOf(':');
    const field = colon === -1 ? line : line.slice(0, colon);
    let value = colon === -1 ? '' : line.slice(colon + 1);
    if (value.startsWith(' ')) value = value.slice(1);
    if (field === 'event') eventName = value;
    else if (field === 'data') dataLines.push(value);
  }
  if (!eventName && dataLines.length === 0) return null;
  if (!eventName || dataLines.length === 0) {
    throw new TranslationStreamParseError('malformed_frame', 'SSE frame missing event or data field');
  }
  let parsed: unknown;
  try {
    parsed = JSON.parse(dataLines.join('\n'));
  } catch {
    throw new TranslationStreamParseError('invalid_json', `Invalid JSON in SSE ${eventName} event`);
  }
  if (eventName === 'start') {
    if (!validTranslationStreamStartEvent(parsed)) {
      throw new TranslationStreamParseError('invalid_start', 'Invalid translation stream start event');
    }
    return {
      type: 'start',
      ...(projectTranslationStreamStartEvent(parsed as Record<string, unknown>) as Omit<TranslationStreamStartEvent, 'type'>),
    };
  }
  if (eventName === 'segment') {
    if (!validTranslationStreamSegmentEvent(parsed)) {
      throw new TranslationStreamParseError('invalid_segment', 'Invalid translation stream segment event');
    }
    return {
      type: 'segment',
      ...(projectTranslationStreamSegmentEvent(parsed as Record<string, unknown>) as Omit<TranslationStreamSegmentEvent, 'type'>),
    };
  }
  if (eventName === 'progress') {
    if (!validTranslationStreamProgressEvent(parsed)) {
      throw new TranslationStreamParseError('invalid_progress', 'Invalid translation stream progress event');
    }
    return {
      type: 'progress',
      ...(projectTranslationStreamProgressEvent(parsed as Record<string, unknown>) as Omit<TranslationStreamProgressEvent, 'type'>),
    };
  }
  if (eventName === 'complete') {
    if (!validCompletePayload(parsed)) {
      throw new TranslationStreamParseError('invalid_complete', 'Invalid translation stream complete event');
    }
    return { type: 'complete', ...parsed };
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
  throw new TranslationStreamParseError('unknown_event', `Unsupported SSE event: ${eventName}`);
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
      const sep = /\r\n\r\n|\n\n|\r\r/u.exec(buffer);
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
 * Assemble arrived preview segments in ascending segment index order into readable, copyable text.
 * Preserves inter-segment source separators when spans have gaps, and handles zero-length spans cleanly.
 */
export function assembleStreamPreview(
  segments: readonly TranslationStreamSegmentEvent[],
  source?: string,
): string {
  if (segments.length === 0) return '';
  const ordered = [...segments].sort((a, b) => a.index - b.index);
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

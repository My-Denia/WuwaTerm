// @ts-check
import { pickWire } from './wire-pick.js';
import {
  TRANSLATION_STREAM_SHAPES,
  validTranslationStreamDraftEvent,
  validTranslationStreamProgressEvent,
  validTranslationStreamSegmentEvent,
  validTranslationStreamStartEvent,
} from './knowledge-inspect.js';

export const FRAME_SEPARATOR = /\r\n\r\n|\n\n|\r\r/u;

export class TranslationStreamParseError extends Error {
  /** @param {string} code @param {string} message */
  constructor(code, message) {
    super(message);
    this.name = 'TranslationStreamParseError';
    this.code = code;
  }
}

/** Decode one block. `parsed` is the event cut to the fields this Web reads; `raw` is all of it, for the sensitive-value check.
 * Terminal payloads have different upstream and browser contracts, so their caller judges them.
 * @param {string} rawBlock
 */
export function decodeStreamFrame(rawBlock) {
  const lines = rawBlock.split(/\r\n|\n|\r/u);
  let eventName = '';
  const dataLines = [];
  let hasComment = false;
  for (const line of lines) {
    if (!line) continue;
    if (line.startsWith(':')) {
      hasComment = true;
      continue;
    }
    const colon = line.indexOf(':');
    const field = colon === -1 ? line : line.slice(0, colon);
    let value = colon === -1 ? '' : line.slice(colon + 1);
    if (value.startsWith(' ')) value = value.slice(1);
    if (field === 'event') eventName = value;
    else if (field === 'data') dataLines.push(value);
  }
  if (!eventName && dataLines.length === 0) return { eventName, hasComment, parsed: null, raw: null };
  if (!eventName || dataLines.length === 0) {
    throw new TranslationStreamParseError('malformed_frame', 'SSE frame missing event or data field');
  }
  let raw;
  try {
    raw = JSON.parse(dataLines.join('\n'));
  } catch {
    throw new TranslationStreamParseError('invalid_json', `Invalid JSON in SSE ${eventName} event`);
  }
  const parsed = Object.hasOwn(TRANSLATION_STREAM_SHAPES, eventName)
    ? pickWire(raw, TRANSLATION_STREAM_SHAPES[/** @type {keyof typeof TRANSLATION_STREAM_SHAPES} */ (eventName)])
    : raw;
  switch (eventName) {
    case 'start':
      if (!validTranslationStreamStartEvent(parsed)) throw new TranslationStreamParseError('invalid_start', 'Invalid start event');
      break;
    case 'draft':
      // A draft must never fail a paid translation: one this Web cannot read is skipped.
      if (!validTranslationStreamDraftEvent(parsed)) return { eventName: '', hasComment, parsed: null, raw: null };
      break;
    case 'segment':
      if (!validTranslationStreamSegmentEvent(parsed)) throw new TranslationStreamParseError('invalid_segment', 'Invalid segment event');
      break;
    case 'progress':
      if (!validTranslationStreamProgressEvent(parsed)) throw new TranslationStreamParseError('invalid_progress', 'Invalid progress event');
      break;
    case 'complete':
    case 'error':
      break;
    default:
      throw new TranslationStreamParseError('unknown_event', 'Unsupported SSE event');
  }
  return { eventName, parsed, raw, hasComment };
}

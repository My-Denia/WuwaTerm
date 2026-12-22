// @ts-check
import {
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

/** Decode one block. Terminal payloads have different upstream and browser contracts.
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
  if (!eventName && dataLines.length === 0) return { eventName, hasComment, parsed: null };
  if (!eventName || dataLines.length === 0) {
    throw new TranslationStreamParseError('malformed_frame', 'SSE frame missing event or data field');
  }
  let parsed;
  try {
    parsed = JSON.parse(dataLines.join('\n'));
  } catch {
    throw new TranslationStreamParseError('invalid_json', `Invalid JSON in SSE ${eventName} event`);
  }
  switch (eventName) {
    case 'start':
      if (!validTranslationStreamStartEvent(parsed)) throw new TranslationStreamParseError('invalid_start', 'Invalid start event');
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
  return { eventName, parsed, hasComment };
}

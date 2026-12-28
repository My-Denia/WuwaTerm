// A stand-in for `POST /api/documents/translations` in tests: cuts units as Core does for a request without protected
// structures, translates the first pending one and answers with the frames Core would send. One request, one unit.
import { SEGMENT_LIMIT, segmentText } from '../../lib/segmentation.ts';

export const frame = (event, data) => `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`;

export function units(body) {
  const list = Array.from(body.source);
  const limit = list.length <= 2000 ? 2000 : SEGMENT_LIMIT;
  return (body.scope ?? [{ start: 0, end: list.length }]).flatMap(({ start, end }) => segmentText(list.slice(start, end).join(''), limit)
    .map(part => ({ start: start + part.start, end: start + part.end, core_start: start + part.core_start, core_end: start + part.core_end })));
}

const direction = body => body.to ?? (/\p{Script=Han}/u.test(body.source) ? 'en' : 'zh');

/**
 * What one request gets. `text` is the unit's source without outer whitespace; `pending` the units not in `done`, the
 * first of which is the one translated (undefined when nothing is left).
 */
export function plan(body) {
  const all = units(body);
  const done = new Set((body.done ?? []).map(item => `${item.start}:${item.end}`));
  const pending = all.filter(unit => !done.has(`${unit.start}:${unit.end}`));
  const unit = pending[0];
  return { all, pending, unit, text: unit ? Array.from(body.source).slice(unit.core_start, unit.core_end).join('') : '', direction: direction(body) };
}

/**
 * The frames of one request, in order. A string `translation` answers one pending unit (with `unit_limit` if more wait);
 * a function `(text, unit, index) => string` answers every pending unit up to `body.max_units` in one stream.
 */
export function frames(body, translation, { requestId = 'req-document', kind = 'llm', drafts = [], extra = {}, modelCalls } = {}) {
  const { all, pending, direction: to } = plan(body);
  const out = [frame('start', { request_id: requestId, direction: to, units: all.length, remaining: pending.length })];
  const source = Array.from(body.source);
  const multi = typeof translation === 'function';
  const delivered = pending.slice(0, multi ? (body.max_units ?? pending.length) : 1);
  delivered.forEach((unit, index) => {
    const text = source.slice(unit.core_start, unit.core_end).join('');
    out.push(frame('unit', unit));
    for (const draft of drafts) out.push(frame('draft', { start: unit.start, text: draft }));
    out.push(frame('segment', { ...unit, text: multi ? translation(text, unit, index) : translation, kind, dictionary_miss: false, ...extra }));
  });
  const left = pending.length - delivered.length;
  out.push(frame('complete', { status: left ? 'partial' : 'done', ...(left ? { reason: 'unit_limit' } : {}), usage: { model_calls: modelCalls ?? (kind === 'llm' ? delivered.length : 0) } }));
  return out;
}

export const SSE_HEADERS = { 'content-type': 'text/event-stream' };

/** A whole reply for a Playwright fake of the route. */
export function fulfillDocument(route, body, translation, options) {
  return route.fulfill({ headers: SSE_HEADERS, body: frames(body, translation, options).join('') });
}

/** A whole reply for a Node fake of the route. */
export function documentResponse(body, translation, options) {
  return new Response(frames(body, translation, options).join(''), { status: 200, headers: SSE_HEADERS });
}

/** A refusal of the route, as the proxy answers one before any stream. */
export const refusal = (status, reason, { headers = {}, ...body } = {}) => Response.json({ status: 'unavailable', reason, ...body }, { status, headers });

/**
 * A controller's `streamPost` over the route. `reply(text, body, n)` says what the n-th request gets: the model's text for
 * the pending unit, or a whole `Response`; it may be a promise, which an aborted request leaves unanswered. `calls` keeps the
 * request bodies.
 */
export function documentRoute(reply = text => `EN ${text}`, options) {
  const calls = [];
  const streamPost = async (path, body, init = {}) => {
    calls.push({ path, body, signal: init.signal });
    const stopped = () => new DOMException('Aborted', 'AbortError');
    const answer = await new Promise((resolve, reject) => {
      if (init.signal?.aborted) return reject(stopped());
      init.signal?.addEventListener('abort', () => reject(stopped()), { once: true });
      Promise.resolve(reply(plan(body).text, body, calls.length)).then(resolve, reject);
    });
    return answer instanceof Response ? answer : documentResponse(body, answer, options);
  };
  return { streamPost, calls };
}

/** The source text of each range of `done`, in order. */
export const doneTexts = body => (body.done ?? []).map(item => Array.from(body.source).slice(item.start, item.end).join(''));

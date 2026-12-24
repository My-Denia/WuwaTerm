// @ts-check
// Server-sent event framing, shared by the proxy and the browser.
export const FRAME_SEPARATOR = /\r\n\r\n|\n\n|\r\r/u;

/**
 * The event name and data of one block, joined as the SSE format says.
 * @param {string} rawBlock
 */
export function readSseBlock(rawBlock) {
  let eventName = '';
  const dataLines = [];
  let hasComment = false;
  for (const line of rawBlock.split(/\r\n|\n|\r/u)) {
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
  return { eventName, data: dataLines.join('\n'), hasComment };
}

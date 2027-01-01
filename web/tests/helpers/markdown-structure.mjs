/**
 * Structural probe for tests: counts markdown structure that appears OUTSIDE
 * code regions. The serializer emits every heading itself and never emits a
 * link or a raw HTML tag, so any surplus here means user text escaped.
 */
export function markdownStructure(markdown) {
  const headings = [];
  let links = 0;
  let htmlTags = 0;
  let fenceLength = 0;
  for (const line of markdown.split('\n')) {
    const fence = /^(`{3,})\s*$/u.exec(line);
    if (fence) {
      if (fenceLength === 0) fenceLength = fence[1].length;
      else if (fence[1].length >= fenceLength) fenceLength = 0;
      continue;
    }
    if (fenceLength > 0) continue;
    const outsideCode = line.replace(/`{2,} .*? `{2,}/gu, '').replace(/`[^`]*`/gu, '');
    const heading = /^#{1,6} (.*)$/u.exec(outsideCode);
    if (heading) headings.push(heading[1]);
    links += (outsideCode.match(/\]\(/gu) ?? []).length;
    htmlTags += (outsideCode.match(/<[a-zA-Z!/]/gu) ?? []).length;
  }
  return { headings, links, htmlTags };
}

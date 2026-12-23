// Long-manuscript workbench consistency: verified structure highlights stay aligned through separator, in-core,
// cross-segment and multi-change edits, and repeated edit / segment-switch / undo / redo keeps segment order, term
// review state and editor marks in step. The layer-1 rows are the document-wide record of which segment results
// exist; the marks in the rendered part of the editor are the real offsets those results paint. Every /api answer
// is a local fake; nothing reaches a service or a model.
import { test, expect } from '@playwright/test';
import { expectEditorValue, fillEditor, readEditorValue } from '../helpers/editor.mjs';
import { msg } from '../../lib/messages.ts';
import { downloadFrom, fillPair, openWorkbench } from '../helpers/semantic-routes.mjs';

const M = msg('zh');
const CAPS = ['structure-check-v1'];
const STATE = ['current', 'current', 'current', 'current'];

// Long 4-paragraph fixture whose sole real Layer 1 finding per segment is a missing
// `{0}` placeholder at offset 0 (no unmatched digits), while keeping `今汐` / `Jinhsi`
// in every segment for term checks. Verified locally by the WASM kernel with 0 HTTP calls.
const ZH_WORDS = ['甲', '乙', '丙', '丁'];
const EN_WORDS = ['Alpha', 'Beta', 'Gamma', 'Delta'];
const longBodyZh = i => Array.from({ length: 80 }, () => `本段${ZH_WORDS[i]}内容用于长稿一致性测试句子。`).join('');
const longBodyEn = i => Array.from({ length: 34 }, () => `Paragraph ${EN_WORDS[i]} consistency test sentence text. `).join('').trim();
const structurePair = (n = 4) => ({
  source: Array.from({ length: n }, (_, i) => `{0}今汐在${ZH_WORDS[i]}段出场。${longBodyZh(i)}`).join('\n\n'),
  target: Array.from({ length: n }, (_, i) => `Jinhsi appears in section ${EN_WORDS[i]}. ${longBodyEn(i)}`).join('\n\n'),
});

/** Rendered marks with their document offsets, read straight from the CM6 view (BMP-only fixture, so offsets are scalars). */
const marks = page => page.locator('#review-source').evaluate(el => {
  const view = el.__cm6View ?? el.cmView?.view;
  return Array.from(el.querySelectorAll('.cm-wt-hl-structure')).map(node => ({ text: node.textContent, from: view.posAtDOM(node, 0) }));
});
/** Offsets of every structure highlight the editor holds, rendered or not. */
const records = page => page.locator('#review-source').evaluate(el => {
  const view = el.__cm6View ?? el.cmView?.view;
  const found = [];
  for (const set of view.state.facet(view.constructor.decorations)) {
    if (typeof set === 'function') continue;
    for (const at = set.iter(); at.value; at.next()) if (String(at.value.spec.class).includes('cm-wt-hl-structure')) found.push(at.from);
  }
  return found;
});
const states = page => page.locator('.segment-chip').evaluateAll(list => list.map(chip => chip.getAttribute('data-term-state')));
const rows = page => page.locator('.layer-structure .structure-segment');
const offsetsOf = text => {
  const offsets = [];
  let at = 0;
  for (const paragraph of text.split('\n\n')) { offsets.push(at); at += paragraph.length + 2; }
  return offsets;
};
const settle = page => page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
const dispatch = (page, change) => page.locator('#review-source').evaluate((el, spec) => {
  const view = el.__cm6View ?? el.cmView?.view;
  view.dispatch({ changes: spec });
}, change);
/** Bring an offset into the rendered part of the editor without moving the caret. */
const show = async (page, offset) => {
  await page.locator('#review-source').evaluate((el, at) => {
    const view = el.__cm6View ?? el.cmView?.view;
    view.dispatch({ effects: view.constructor.scrollIntoView(at, { y: 'start' }) });
  }, offset);
  await settle(page);
};
async function runStructure(page, expectedRows) {
  await page.locator('.layer-structure .actions button').click();
  await expect(page.locator('.layer-structure')).toHaveAttribute('data-phase', 'done');
  await expect(rows(page)).toHaveCount(expectedRows);
  await expect.poll(async () => (await marks(page)).length).toBeGreaterThan(0);
}
const undo = page => page.getByRole('button', { name: M.review.undo, exact: true }).click();

test('structure highlights stay aligned through separator, in-core, cross-segment and multi-change edits', async ({ page }) => {
  const { source, target } = structurePair(4);
  const rec = await openWorkbench(page, { capabilities: CAPS });
  await fillPair(page, source, target);
  await expect(page.locator('.segment-chip')).toHaveCount(4);
  await runStructure(page, 4);
  expect(rec.structure).toHaveLength(0);

  // CM6 also renders the caret's line when it is out of view. With the caret on the last paragraph its mark is in the
  // DOM beside the first one, so the edits below have a mark after them to move or drop.
  await page.locator('#review-source').evaluate(el => {
    const view = el.__cm6View ?? el.cmView?.view;
    view.dispatch({ selection: { anchor: view.state.doc.length } });
  });
  const offsets = offsetsOf(source);
  const base = await marks(page);
  expect(base.map(mark => mark.from)).toContain(offsets[3]);
  expect(base.map(mark => mark.text)).toEqual(base.map(() => '{0}'));
  for (const mark of base) expect(offsets).toContain(mark.from);

  // 1) Whitespace between two segments: outside every core, so no result is invalidated. Marks after the insertion
  //    move with it locally, and the deferred re-derivation from the same results agrees at the same offsets.
  const separator = source.indexOf('\n\n');
  await dispatch(page, { from: separator, to: separator, insert: ' ' });
  const shifted = base.map(mark => ({ text: mark.text, from: mark.from > separator ? mark.from + 1 : mark.from }));
  expect(await marks(page)).toEqual(shifted);
  await settle(page);
  expect(await marks(page)).toEqual(shifted);
  await expect(rows(page)).toHaveCount(4);
  await undo(page);
  await expect.poll(() => marks(page)).toEqual(base);

  // 2) An edit inside one segment's core: the untouched marks keep their text and move with the insertion; the
  //    edited segment's result is dropped once the deferred derivation catches up (never left pointing at it).
  const inside = offsets[1] + 3;
  await dispatch(page, { from: inside, to: inside, insert: 'zz' });
  const kept = base.map(mark => ({ text: mark.text, from: mark.from > inside ? mark.from + 2 : mark.from }));
  expect(await marks(page)).toEqual(kept);
  await expect(rows(page)).toHaveCount(3);
  expect((await marks(page)).some(mark => mark.from === offsets[1])).toBe(false);
  await undo(page);
  await expect.poll(() => marks(page)).toEqual(base);
  await expect(rows(page)).toHaveCount(4);

  // 3) One replacement that crosses a segment boundary (and re-adds the separator) invalidates exactly the two
  //    segments it touches; the untouched two keep their results and their marks.
  await dispatch(page, { from: offsets[2] + 5, to: offsets[3] + 5, insert: '\n\n' });
  await expect(rows(page)).toHaveCount(2);
  const crossed = await marks(page);
  expect(crossed.length).toBeGreaterThan(0);
  expect(crossed.every(mark => mark.from < offsets[2])).toBe(true);
  await undo(page);
  await expect(rows(page)).toHaveCount(4);
  await expect.poll(() => marks(page)).toEqual(base);

  // 4) Two changes in one transaction, in two different segments: both results drop, the other two survive at the
  //    offsets the two changes put them at (the deletion shifts both, the insertion shifts the last one back).
  await dispatch(page, [{ from: offsets[0] + 5, to: offsets[0] + 6, insert: '' }, { from: offsets[2] + 5, to: offsets[2] + 5, insert: 'q' }]);
  await expect(rows(page)).toHaveCount(2);
  const survivors = [offsets[1] - 1, offsets[3]];
  // The editor holds both surviving records; the DOM has only those near the view or the caret.
  await expect.poll(() => records(page)).toEqual(survivors);
  await show(page, survivors[0]);
  const multi = await marks(page);
  expect(multi.length).toBeGreaterThan(0);
  for (const mark of multi) expect(survivors).toContain(mark.from);
  await show(page, 0);
  await undo(page);
  await expect(rows(page)).toHaveCount(4);
  await expect.poll(() => marks(page)).toEqual(base);

  // 5) A replacement is a different document: every old result and mark goes, and a fresh check lands on the new text.
  const replaced = source.split('\n\n').map(paragraph => `${paragraph}（改）`).join('\n\n');
  await fillEditor(page, '#review-source', replaced);
  expect(await marks(page)).toEqual([]);
  await expect(rows(page)).toHaveCount(0);
  await runStructure(page, 4);
  for (const mark of await marks(page)) expect(offsetsOf(replaced)).toContain(mark.from);
  // Undoing back to the original text leaves the results of the replaced text behind: they never repaint this
  // document, and no mark survives the replacement.
  await undo(page);
  await expect(rows(page)).toHaveCount(0);
  expect(await marks(page)).toEqual([]);
});

test('repeated edit, segment switch, undo and redo keep segment order, review state and marks aligned', async ({ page }) => {
  const { source, target } = structurePair(4);
  const rec = await openWorkbench(page, { capabilities: CAPS });
  await fillPair(page, source, target);
  const chips = page.locator('.segment-chip');
  await expect(chips).toHaveCount(4);

  // A term record per segment: the review state each round has to track, alongside the editor marks.
  await page.locator('.long-tools .long-terms button').click();
  await expect.poll(() => rec.reviews.length).toBe(4);
  await expect(page.locator('.run-phase')).toHaveAttribute('data-run-state', 'done');
  expect(await states(page)).toEqual(STATE);
  await runStructure(page, 4);
  expect(rec.structure).toHaveLength(0);
  const baseMarks = await marks(page);
  const baseText = await readEditorValue(page, '#review-source');
  const baseSaved = JSON.parse((await downloadFrom(page, '保存稿件')).text);

  for (let round = 0; round < 6; round += 1) {
    const index = round % 4;
    await chips.nth(index).locator('button').first().click();
    await expect(chips.nth(index)).toHaveAttribute('data-current', 'true');
    const before = await readEditorValue(page, '#review-source');
    const offsets = offsetsOf(before);
    const inside = offsets[index] + 3;
    await dispatch(page, { from: inside, to: inside, insert: 'zz' });

    // Only the edited segment needs a new check; the others keep their current record.
    await expect.poll(() => states(page)).toEqual(STATE.map((state, at) => (at === index ? 'pending' : state)));
    // Its result is gone (the layer rows prove it document-wide); the touched marks carry no stale offset.
    await expect(rows(page)).toHaveCount(3);
    const after = await marks(page);
    expect(after.some(mark => mark.from === offsets[index])).toBe(false);
    for (const mark of after) {
      expect(mark.text).toBe('{0}');
      expect(offsetsOf(await readEditorValue(page, '#review-source'))).toContain(mark.from);
    }

    // The saved manuscript follows the text and the selected segment: no segment drifts off its paragraph.
    const edited = await readEditorValue(page, '#review-source');
    const saved = JSON.parse((await downloadFrom(page, '保存稿件')).text);
    expect(saved.source).toBe(edited);
    expect(saved.progress.current).toBe(index);
    expect(saved.segments.map(record => record.source_start)).toEqual(offsetsOf(edited));

    // One undo restores the text, every current record and every mark: nothing stays stale behind it.
    await undo(page);
    await expectEditorValue(page, '#review-source', baseText);
    await expect.poll(() => states(page)).toEqual(STATE);
    await expect(rows(page)).toHaveCount(4);
    await expect.poll(() => marks(page)).toEqual(baseMarks);
    const restored = JSON.parse((await downloadFrom(page, '保存稿件')).text);
    expect({ source: restored.source, target: restored.target, segments: restored.segments })
      .toEqual({ source: baseSaved.source, target: baseSaved.target, segments: baseSaved.segments });

    // Redo repeats the edit and its consequences, and a second undo cleans up again.
    await page.getByRole('button', { name: M.workspace.redo, exact: true }).click();
    await expect.poll(() => states(page)).toEqual(STATE.map((state, at) => (at === index ? 'pending' : state)));
    await expect(rows(page)).toHaveCount(3);
    await undo(page);
    await expectEditorValue(page, '#review-source', baseText);
    await expect(rows(page)).toHaveCount(4);
    await expect.poll(() => marks(page)).toEqual(baseMarks);
  }
});

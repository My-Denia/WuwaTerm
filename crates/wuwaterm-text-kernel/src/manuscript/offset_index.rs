//! Disjoint spans in one editor's reading order. Fenwick entries are
//! differences between block bases, so a suffix translation is one add.
use super::{HashMap, Span};

const B: usize = 64;

#[derive(Default)]
struct Block {
    id: usize,
    first: usize,
    slots: Vec<u32>,
    rel_spans: Vec<Span>,
}

#[derive(Default)]
pub(super) struct ChunkedOffsetIndex {
    blocks: Vec<Block>,
    bit: Vec<isize>,
    // Position entries refer to block IDs so a split never renumbers
    // slots in a distant block.
    positions: HashMap<u32, (usize, usize)>,
    directory: HashMap<usize, usize>,
    next_id: usize,
}

fn translate(span: Span, delta: isize) -> Span {
    span.map(|x| x.checked_add_signed(delta).unwrap())
}

impl ChunkedOffsetIndex {
    pub fn new(entries: &[(u32, Span)]) -> Self {
        let mut index = Self::default();
        for chunk in entries.chunks(B) {
            let (slots, rel_spans) = chunk.iter().copied().unzip();
            index.blocks.push(Block {
                id: index.next_id,
                first: 0,
                slots,
                rel_spans,
            });
            index.next_id += 1;
        }
        index.rebuild();
        index
    }

    pub fn len(&self) -> usize {
        self.positions.len()
    }

    fn add(&mut self, block: usize, delta: isize) {
        let mut i = block + 1;
        while i < self.bit.len() {
            self.bit[i] += delta;
            i += i & i.wrapping_neg();
        }
    }

    fn base(&self, block: usize) -> isize {
        let mut sum = 0;
        let mut i = block + 1;
        while i > 0 {
            sum += self.bit[i];
            i &= i - 1;
        }
        sum
    }

    fn register(&mut self, i: usize, base: isize) {
        let block = &mut self.blocks[i];
        for (p, span) in block.rel_spans.iter_mut().enumerate() {
            *span = translate(*span, -base);
            self.positions.insert(block.slots[p], (block.id, p));
        }
    }

    // Rebuild the directory only when block sizes change. Input spans
    // are absolute. Splitting/merging never changes an occurrence's slot.
    fn rebuild(&mut self) {
        self.bit = vec![0; self.blocks.len() + 1];
        self.positions.clear();
        let (mut first, mut prev) = (0, 0);
        for i in 0..self.blocks.len() {
            self.directory.insert(self.blocks[i].id, i);
            self.blocks[i].first = first;
            first += self.blocks[i].slots.len();
            let base = self.blocks[i].rel_spans[0][0] as isize;
            self.add(i, base - prev);
            self.register(i, base);
            prev = base;
        }
    }

    fn locate(&self, rank: usize) -> (usize, usize) {
        let i = self.blocks.partition_point(|b| b.first <= rank) - 1;
        (i, rank - self.blocks[i].first)
    }

    pub fn slot(&self, rank: usize) -> u32 {
        let (i, p) = self.locate(rank);
        self.blocks[i].slots[p]
    }

    pub fn rank(&self, slot: u32) -> usize {
        let (id, p) = self.positions[&slot];
        let i = self.directory[&id];
        self.blocks[i].first + p
    }

    pub fn span(&self, slot: u32) -> Option<Span> {
        let &(id, p) = self.positions.get(&slot)?;
        let i = self.directory[&id];
        Some(translate(self.blocks[i].rel_spans[p], self.base(i)))
    }

    // Binary lifting reads one tree cell per level, including when
    // several empty spans share the same offset across a block seam.
    pub fn partition_point(&self, pred: impl Fn(Span) -> bool) -> usize {
        let (mut i, mut base) = (0, 0);
        let mut step = self.blocks.len().next_power_of_two();
        while step > 0 {
            let next = i + step;
            if next <= self.blocks.len() {
                let offset = base + self.bit[next];
                if pred(translate(
                    *self.blocks[next - 1].rel_spans.last().unwrap(),
                    offset,
                )) {
                    i = next;
                    base = offset;
                }
            }
            step >>= 1;
        }
        let Some(block) = self.blocks.get(i) else {
            return self.len();
        };
        let offset = self.base(i);
        block.first
            + block
                .rel_spans
                .partition_point(|&s| pred(translate(s, offset)))
    }

    pub fn entries(&self, start: usize, end: usize) -> Vec<(u32, Span)> {
        (start..end)
            .map(|p| {
                let s = self.slot(p);
                (s, self.span(s).unwrap())
            })
            .collect()
    }

    // Replace in absolute coordinates and translate everything after the
    // replaced range. A negative shift may also move the first span.
    pub fn replace(&mut self, start: usize, count: usize, rows: &[(u32, Span)], delta: isize) {
        if count != rows.len() || count > 2 * B {
            self.resize(start, count, rows, delta);
            return;
        }
        if start == self.len() {
            return;
        }
        let (first, _) = self.locate(start);
        let (last, _) = self.locate(start + count.saturating_sub(1));
        let reordered = rows
            .iter()
            .enumerate()
            .any(|(p, e)| self.slot(start + p) != e.0);
        if reordered {
            for p in start..start + count {
                let slot = self.slot(p);
                self.positions.remove(&slot);
            }
        }
        for i in first..=last {
            let base = self.base(i);
            let b = &mut self.blocks[i];
            for (pos, span) in b.rel_spans.iter_mut().enumerate() {
                let rank = b.first + pos;
                *span = if rank < start {
                    translate(*span, base)
                } else if rank < start + count {
                    let (slot, s) = rows[rank - start];
                    b.slots[pos] = slot;
                    s
                } else {
                    translate(*span, base + delta)
                };
            }
            let new_base = b.rel_spans[0][0] as isize;
            if reordered {
                self.register(i, new_base);
            } else {
                for span in &mut b.rel_spans {
                    *span = translate(*span, -new_base);
                }
            }
            self.add(i, new_base - base);
            self.add(i + 1, base - new_base);
        }
        self.add(last + 1, delta);
    }

    fn resize(&mut self, start: usize, count: usize, rows: &[(u32, Span)], delta: isize) {
        if self.blocks.is_empty() {
            *self = Self::new(rows);
            return;
        }
        let (mut first, _) = self.locate(start);
        let (mut last, _) = self.locate(start + count);
        let mut lo = self.blocks[first].first;
        let mut hi = self.blocks[last].first + self.blocks[last].slots.len();
        if hi - lo - count + rows.len() < B / 2 {
            if last + 1 < self.blocks.len() {
                last += 1;
                hi += self.blocks[last].slots.len();
            } else if first > 0 {
                first -= 1;
                lo = self.blocks[first].first;
            }
        }
        let mut local = self.entries(lo, start);
        local.extend_from_slice(rows);
        local.extend(
            self.entries(start + count, hi)
                .into_iter()
                .map(|(slot, s)| (slot, translate(s, delta))),
        );
        let mut bases: Vec<_> = (0..self.blocks.len())
            .map(|i| self.base(i) + if i > last { delta } else { 0 })
            .collect();
        for block in &self.blocks[first..=last] {
            for slot in &block.slots {
                self.positions.remove(slot);
            }
            self.directory.remove(&block.id);
        }
        let mut replacement = Vec::new();
        let mut offsets = Vec::new();
        let mut rest = local.as_slice();
        while !rest.is_empty() {
            let n = if rest.len() > 2 * B { B } else { rest.len() };
            let (part, remaining) = rest.split_at(n);
            rest = remaining;
            let (slots, rel_spans) = part.iter().copied().unzip();
            offsets.push(part[0].1[0] as isize);
            replacement.push(Block {
                id: self.next_id,
                first: 0,
                slots,
                rel_spans,
            });
            self.next_id += 1;
        }
        let end = first + replacement.len();
        self.blocks.splice(first..=last, replacement);
        bases.splice(first..=last, offsets);
        self.bit = vec![0; bases.len() + 1];
        let (mut rank, mut previous) = (0, 0);
        for (i, base) in bases.into_iter().enumerate() {
            let block = &mut self.blocks[i];
            block.first = rank;
            rank += block.slots.len();
            self.directory.insert(block.id, i);
            if (first..end).contains(&i) {
                self.register(i, base);
            }
            self.add(i, base - previous);
            previous = base;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn random_splices_moves_empty_spans_and_negative_shifts() {
        let mut rows: Vec<_> = (0..257usize)
            .map(|i| (i as u32, [2 * i, 2 * i + 2]))
            .collect();
        let mut index = ChunkedOffsetIndex::new(&rows);
        let mut seed = 31u32;
        let mut random = |n: usize| {
            seed = seed.wrapping_mul(1664525).wrapping_add(1013904223);
            seed as usize % n
        };
        for next in 257..2257 {
            let i = random(rows.len() + 1);
            let n = random(4).min(rows.len() - i);
            let x = if i == 0 { 0 } else { rows[i - 1].1[1] };
            let y = if n == 0 { x } else { rows[i + n - 1].1[1] };
            let mut at = x;
            let mut add = vec![];
            for k in 0..random(4) {
                let end = at + random(6);
                let slot = if k < n {
                    rows[i + k].0
                } else {
                    next * 4 + k as u32
                };
                add.push((slot, [at, end]));
                at = end;
            }
            let delta = at as isize - y as isize;
            index.replace(i, n, &add, delta);
            for (_, span) in &mut rows[i + n..] {
                *span = span.map(|v| (v - y) + at);
            }
            rows.splice(i..i + n, add);
            if rows.len() > 1 && next % 7 == 0 {
                let a = random(rows.len());
                let b = random(rows.len());
                let range = a.min(b)..=a.max(b);
                let tmp = rows[a].0;
                rows[a].0 = rows[b].0;
                rows[b].0 = tmp;
                index.replace(*range.start(), range.clone().count(), &rows[range], 0);
            }
            assert_eq!(index.entries(0, index.len()), rows);
            for (rank, &(slot, _)) in rows.iter().enumerate() {
                assert_eq!(index.rank(slot), rank);
            }
            for offset in [x, at, random(at + 1)] {
                assert_eq!(
                    index.partition_point(|s| s[1] <= offset),
                    rows.partition_point(|r| r.1[1] <= offset)
                );
                assert_eq!(
                    index.partition_point(|s| s[0] < offset),
                    rows.partition_point(|r| r.1[0] < offset)
                );
            }
        }
        index.replace(0, rows.len(), &[], 0);
        assert_eq!(index.len(), 0);
        index.replace(0, 0, &[(0, [0, 0]); 1], 0);
        assert_eq!(index.span(0), Some([0, 0]));
    }
}

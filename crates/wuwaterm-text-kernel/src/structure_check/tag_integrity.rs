//! Paired inline-tag integrity for already-paired translation segments.
//!
//! `structure-check-v1` compares markup tokens as a multiset and checks that
//! each side nests correctly on its own. That misses a draft which keeps every
//! opener and closer but flattens a nested pair into siblings, swaps two
//! nested pairs, duplicates a whole subtree, or wraps one in an extra parent.
//! This determination reuses the same scanner and compares the nesting trees
//! of tags that are provably paired in the source.
//!
//! It deliberately does not replace `structure-check-v1`: it answers one
//! tri-state question for the translation layer and leaves ordinary
//! placeholders, non-tag angle brackets and unpaired text to the existing
//! checks.

use std::collections::{HashMap, HashSet};

use super::markup::{MarkupToken, attribute_signature, markup_tokens};

/// Outcome of comparing the source's provably paired tags with the target.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum PairedTagIntegrity {
    /// The source has no valid open/close pair, so there is nothing to check.
    NoPairedSource,
    /// Every source pair survives in the target, with the same attributes,
    /// count, nesting and subtree ownership, and no target markup is left over.
    Faithful,
    /// At least one source pair is lost, mismatched, duplicated or re-nested,
    /// or the complete source has target markup it cannot account for.
    Damaged,
}

impl PairedTagIntegrity {
    /// The Python-facing form: `None` for no source pair, otherwise the verdict.
    pub const fn as_option_bool(self) -> Option<bool> {
        match self {
            Self::NoPairedSource => None,
            Self::Faithful => Some(true),
            Self::Damaged => Some(false),
        }
    }
}

#[derive(Debug)]
struct Pair {
    open_token: usize,
    close_token: usize,
    name: String,
    attribute_signature: String,
}

#[derive(Debug)]
struct OpenTag {
    token: usize,
    name: String,
    attribute_signature: String,
}

#[derive(Debug)]
struct PairNode {
    name: String,
    attribute_signature: String,
    children: Vec<usize>,
}

#[derive(Debug)]
struct PairForest {
    nodes: Vec<PairNode>,
    roots: Vec<usize>,
}

#[derive(Debug, Default)]
struct PairScan {
    pairs: Vec<Pair>,
    /// Tag tokens that never became part of a provable pair.
    dangling_openers: Vec<usize>,
    dangling_closers: Vec<usize>,
}

impl PairScan {
    /// Whether every non-self-closing tag token belongs to a recorded pair.
    fn is_complete(&self) -> bool {
        self.dangling_openers.is_empty() && self.dangling_closers.is_empty()
    }
}

/// Scan tag tokens for valid open/close pairs and unpaired tags.
///
/// A closer matches the nearest still-open tag of its name. When it is not the
/// top of the stack, the openers above it are dropped as an HTML parser drops
/// void or malformed tags, and the pair itself is not recorded: it is not
/// provably valid while another tag is still open inside it. A closer with no
/// opener is ignored, so unpaired text never creates a pair by itself.
fn collect_pairs(tokens: &[MarkupToken], skip: &HashSet<usize>) -> PairScan {
    let mut open: Vec<OpenTag> = Vec::new();
    let mut open_by_name: HashMap<String, Vec<usize>> = HashMap::new();
    let mut scan = PairScan::default();

    for (index, token) in tokens.iter().enumerate() {
        if skip.contains(&index) {
            continue;
        }
        let Some(tag) = token.tag_info.as_ref() else {
            continue;
        };
        if tag.is_self_closing {
            continue;
        }
        if !tag.is_closing {
            let (attribute_start, attribute_end) = tag.attribute_range;
            let signature =
                attribute_signature(&tag.name, &token.span.text[attribute_start..attribute_end]);
            open_by_name
                .entry(tag.name.clone())
                .or_default()
                .push(open.len());
            open.push(OpenTag {
                token: index,
                name: tag.name.clone(),
                attribute_signature: signature,
            });
            continue;
        }
        let Some(position) = open_by_name
            .get(&tag.name)
            .and_then(|positions| positions.last().copied())
        else {
            scan.dangling_closers.push(index);
            continue;
        };
        let popped = open.len() - position;
        while open.len() > position + 1 {
            let entry = open.pop().expect("the opener stack is not empty");
            if let Some(positions) = open_by_name.get_mut(&entry.name) {
                positions.pop();
            }
            scan.dangling_openers.push(entry.token);
        }
        let opener = open.pop().expect("the matched opener is the last popped entry");
        if let Some(positions) = open_by_name.get_mut(&opener.name) {
            positions.pop();
        }
        if popped > 1 {
            // The closer matched across an unfinished tag, so neither side is
            // provably paired.
            scan.dangling_openers.push(opener.token);
            scan.dangling_closers.push(index);
            continue;
        }
        let OpenTag {
            token: open_token,
            name,
            attribute_signature,
        } = opener;
        scan.pairs.push(Pair {
            open_token,
            close_token: index,
            name,
            attribute_signature,
        });
    }
    scan.dangling_openers.extend(open.iter().map(|entry| entry.token));
    scan
}

/// Turn pairs into a forest using interval containment.
///
/// Pairs from `collect_pairs` are laminar (a pair closes everything opened
/// after it), so the nearest enclosing pair is the parent.
fn build_nodes(mut pairs: Vec<Pair>) -> PairForest {
    pairs.sort_unstable_by_key(|pair| pair.open_token);
    let mut parents: Vec<Option<usize>> = Vec::with_capacity(pairs.len());
    let mut stack: Vec<usize> = Vec::new();
    for (id, pair) in pairs.iter().enumerate() {
        while let Some(&top) = stack.last() {
            if pairs[top].close_token < pair.open_token {
                stack.pop();
            } else {
                break;
            }
        }
        parents.push(stack.last().copied());
        stack.push(id);
    }
    let mut nodes: Vec<PairNode> = pairs
        .into_iter()
        .map(|pair| PairNode {
            name: pair.name,
            attribute_signature: pair.attribute_signature,
            children: Vec::new(),
        })
        .collect();
    let mut roots = Vec::new();
    for (id, parent) in parents.into_iter().enumerate() {
        match parent {
            Some(parent) => nodes[parent].children.push(id),
            None => roots.push(id),
        }
    }
    PairForest { nodes, roots }
}

/// Intern each subtree into an exact id: name, attribute signature and the
/// sorted multiset of child ids. No hashing, so two different trees can never
/// collide.
fn subtree_ids(
    nodes: &[PairNode],
    intern: &mut HashMap<(String, String, Vec<u32>), u32>,
) -> Vec<u32> {
    let mut ids = vec![0u32; nodes.len()];
    // A child always opens after its parent, so it has a larger node id and a
    // reverse sweep sees every child before its parent.
    for id in (0..nodes.len()).rev() {
        let mut children: Vec<u32> = nodes[id].children.iter().map(|&child| ids[child]).collect();
        children.sort_unstable();
        let next = u32::try_from(intern.len()).expect("tag count fits in u32");
        let key = (
            nodes[id].name.clone(),
            nodes[id].attribute_signature.clone(),
            children,
        );
        ids[id] = *intern.entry(key).or_insert(next);
    }
    ids
}

fn id_counts(ids: &[u32]) -> HashMap<u32, usize> {
    let mut counts = HashMap::new();
    for &id in ids {
        *counts.entry(id).or_insert(0) += 1;
    }
    counts
}

fn multiset_contains(superset: &[u32], subset: &[u32]) -> bool {
    let mut counts = id_counts(superset);
    for id in subset {
        match counts.get_mut(id) {
            Some(count) if *count > 0 => *count -= 1,
            _ => return false,
        }
    }
    true
}

/// Check whether the target preserves the source's provably paired tags.
///
/// A tag counts only when the source text itself contains its matching closer,
/// so a fragment never reports a pair that a later segment completes. When the
/// source has no unpaired tag left, the target's maximal subtrees must match
/// the source's exactly and the target may not leave markup unpaired: a
/// duplicated subtree, an extra parent layer or a dangling same-name tag is
/// damage. The one exception is a target opener whose name the source never
/// writes: a translated ordinary angle bracket (`<花瓣评分：五颗星>` ->
/// `<Petal Rating: Five Stars>`) can read as such a tag, so up to one per
/// ordinary source bracket run is tolerated. A source fragment with unclosed
/// tags compares only what it can prove, so the missing half of a cross-segment
/// tag is not reported here; callers validate the reassembled full text.
///
/// Sibling subtrees may reorder. Attributes are compared exactly, except that
/// `ano`'s localizable reading is dropped. Self-closing tags, standalone
/// placeholders and unpaired text are outside this determination.
pub fn paired_tag_integrity(source: &str, target: &str) -> PairedTagIntegrity {
    let source_tokens = markup_tokens(source);
    let target_tokens = markup_tokens(target);
    let source_names = tag_names(&source_tokens);
    // Both sides get the same treatment: an opener whose name no closer on
    // either side can match is either ordinary angle-bracket text read as a tag
    // after translation or a marker both sides keep. It was never a provable
    // pair, so skipping it before pairing cannot swallow one; it only stops it
    // from breaking an enclosing pair or downgrading the comparison to the
    // subset branch.
    let (source_skip, mut target_skip) =
        unclosed_marker_skips(&source_tokens, &target_tokens);
    let ordinary_skip = tolerable_target_openers(
        source,
        &source_tokens,
        target,
        &target_tokens,
        &source_names,
        &target_skip,
    );
    target_skip.extend(ordinary_skip);
    let source_scan = collect_pairs(&source_tokens, &source_skip);
    if source_scan.pairs.is_empty() {
        return PairedTagIntegrity::NoPairedSource;
    }
    let source_is_complete = source_scan.is_complete();
    let target_scan = collect_pairs(&target_tokens, &target_skip);
    // Saved before ``pairs`` is moved into ``build_nodes`` below: reading the
    // whole scan afterwards would borrow a partially moved value.
    let target_is_complete = target_scan.is_complete();

    let source_forest = build_nodes(source_scan.pairs);
    let target_forest = build_nodes(target_scan.pairs);

    let mut intern = HashMap::new();
    let source_ids = subtree_ids(&source_forest.nodes, &mut intern);
    let target_ids = subtree_ids(&target_forest.nodes, &mut intern);
    let source_roots: Vec<u32> = source_forest
        .roots
        .iter()
        .map(|&id| source_ids[id])
        .collect();
    let target_roots: Vec<u32> = target_forest
        .roots
        .iter()
        .map(|&id| target_ids[id])
        .collect();

    if source_is_complete {
        if !target_is_complete
            || id_counts(&source_roots) != id_counts(&target_roots)
        {
            return PairedTagIntegrity::Damaged;
        }
        return PairedTagIntegrity::Faithful;
    }
    if !multiset_contains(&target_ids, &source_ids) {
        return PairedTagIntegrity::Damaged;
    }
    // A target may close the source's unfinished tags, but an unresolved
    // opener the source never had is surplus markup, not a cross-segment
    // completion.
    let source_left = dangling_opener_counts(&source_tokens, &source_scan.dangling_openers);
    let target_left = dangling_opener_counts(&target_tokens, &target_scan.dangling_openers);
    if target_left
        .iter()
        .any(|(name, count)| *count > source_left.get(*name).copied().unwrap_or(0))
    {
        return PairedTagIntegrity::Damaged;
    }
    PairedTagIntegrity::Faithful
}

/// The names of every tag the source writes, opening or closing.
fn tag_names(tokens: &[MarkupToken]) -> HashSet<&str> {
    tokens
        .iter()
        .filter_map(|token| token.tag_info.as_ref().map(|tag| tag.name.as_str()))
        .collect()
}

/// The names this side writes as closing tags.
fn closer_names(tokens: &[MarkupToken]) -> HashSet<&str> {
    tokens
        .iter()
        .filter_map(|token| {
            token
                .tag_info
                .as_ref()
                .filter(|tag| tag.is_closing)
                .map(|tag| tag.name.as_str())
        })
        .collect()
}

/// Openers of a name no closer on either side can match, skipped before pairing.
///
/// A name with no closer on either side cannot form a pair on either side, so
/// every occurrence is either an ordinary angle bracket read as a tag after
/// translation or a marker both sides keep. Skipping all source occurrences --
/// even when the target keeps fewer -- cannot swallow a provable pair and stops
/// the marker from hiding an enclosing one. Target occurrences are skipped only
/// up to the source's count: a target surplus stays unresolved and is rejected.
fn unclosed_marker_skips(
    source_tokens: &[MarkupToken],
    target_tokens: &[MarkupToken],
) -> (HashSet<usize>, HashSet<usize>) {
    let source_closers = closer_names(source_tokens);
    let target_closers = closer_names(target_tokens);
    let mut source_open: HashMap<&str, Vec<usize>> = HashMap::new();
    let mut target_open: HashMap<&str, Vec<usize>> = HashMap::new();
    for (index, token) in source_tokens.iter().enumerate() {
        if let Some(tag) = token
            .tag_info
            .as_ref()
            .filter(|tag| !tag.is_closing && !tag.is_self_closing)
        {
            source_open.entry(tag.name.as_str()).or_default().push(index);
        }
    }
    for (index, token) in target_tokens.iter().enumerate() {
        if let Some(tag) = token
            .tag_info
            .as_ref()
            .filter(|tag| !tag.is_closing && !tag.is_self_closing)
        {
            target_open.entry(tag.name.as_str()).or_default().push(index);
        }
    }
    let mut source_skip = HashSet::new();
    let mut target_skip = HashSet::new();
    for (name, opens) in &source_open {
        if source_closers.contains(*name) || target_closers.contains(*name) {
            continue;
        }
        source_skip.extend(opens.iter().copied());
        if let Some(targets) = target_open.get(*name) {
            target_skip.extend(targets.iter().take(opens.len()).copied());
        }
    }
    (source_skip, target_skip)
}

/// Unresolved opener tokens of one side, counted by tag name.
fn dangling_opener_counts<'a>(
    tokens: &'a [MarkupToken],
    dangling_openers: &[usize],
) -> HashMap<&'a str, usize> {
    let mut counts: HashMap<&str, usize> = HashMap::new();
    for &index in dangling_openers {
        if let Some(tag) = tokens[index].tag_info.as_ref() {
            *counts.entry(tag.name.as_str()).or_default() += 1;
        }
    }
    counts
}

/// `<...>` runs the markup scanner did not read as tokens.
///
/// A translated Chinese bracket can become ASCII tag-shaped text
/// (`<花瓣评分：五颗星>` -> `<Petal Rating: Five Stars>`), which the scanner then
/// reads as a tag the source never had. Counting the source's ordinary bracket
/// runs gives the only text the answer may have turned into tags this way.
fn ordinary_angle_brackets(source: &str, tokens: &[MarkupToken]) -> usize {
    let mut count = 0usize;
    let mut cursor = 0usize;
    for token in tokens {
        count += plain_bracket_runs(&source[cursor..token.byte_start]);
        cursor = token.byte_end;
    }
    count + plain_bracket_runs(&source[cursor..])
}

/// Count `<...>` runs in text that carries no markup tokens.
///
/// One linear pass: the nearest preceding `<` is remembered, so the interior
/// scanned for a `>` can never contain another `<` and a run of consecutive
/// `<` never rescans the tail.
fn plain_bracket_runs(text: &str) -> usize {
    let mut count = 0usize;
    let mut open: Option<usize> = None;
    for (index, ch) in text.char_indices() {
        match ch {
            '<' => open = Some(index),
            '>' => {
                if let Some(start) = open.take() {
                    if index > start + 1 {
                        count += 1;
                    }
                }
            }
            _ => {}
        }
    }
    count
}

/// Tag-shaped target openers that may stand in for translated ordinary brackets.
///
/// The source's ordinary `<...>` runs minus the target's own are the quota: a
/// bracket the answer kept as ordinary text cannot also explain an invented
/// tag. A token is skipped only while the quota lasts, when the source never
/// writes a tag of that name -- a same-name dangling tag is damage
/// (`<b>x</b>` -> `<b>x</b><b>`) -- and when the target has no closer of that
/// name (a whole extra pair is a different subtree and stays damage). Closers
/// are never skipped. Skipping happens before pairing, so an ordinary bracket
/// inside a valid pair cannot break that pair.
fn tolerable_target_openers(
    source: &str,
    source_tokens: &[MarkupToken],
    target: &str,
    target_tokens: &[MarkupToken],
    source_names: &HashSet<&str>,
    already_skipped: &HashSet<usize>,
) -> HashSet<usize> {
    let available = ordinary_angle_brackets(source, source_tokens)
        .saturating_sub(ordinary_angle_brackets(target, target_tokens));
    explainable_openers(target_tokens, source_names)
        .into_iter()
        .filter(|index| !already_skipped.contains(index))
        .take(available)
        .collect()
}

/// Opener tokens that cannot be a real pair and whose name the other side never
/// writes.
///
/// A token qualifies when it is an opener (not self-closing), no closer of its
/// name exists on its own side, and the other side writes no tag of that name.
/// A name the other side does write is left alone: it may be the half of a
/// cross-segment pair, and a same-name dangling tag is damage.
fn explainable_openers(
    tokens: &[MarkupToken],
    other_names: &HashSet<&str>,
) -> Vec<usize> {
    let closers = closer_names(tokens);
    tokens
        .iter()
        .enumerate()
        .filter_map(|(index, token)| {
            let tag = token.tag_info.as_ref()?;
            if tag.is_closing || tag.is_self_closing {
                return None;
            }
            if other_names.contains(tag.name.as_str())
                || closers.contains(tag.name.as_str())
            {
                return None;
            }
            Some(index)
        })
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn integrity(source: &str, target: &str) -> PairedTagIntegrity {
        paired_tag_integrity(source, target)
    }

    #[test]
    fn no_valid_source_pair_means_nothing_to_check() {
        for source in [
            "",
            "{0} and %s",
            "a < b and 3 < 4 > 2",
            "<b>unclosed",
            "<br/>",
        ] {
            assert_eq!(
                integrity(source, "anything {0} <b>x</b>"),
                PairedTagIntegrity::NoPairedSource,
                "{source}"
            );
        }
    }

    #[test]
    fn reordered_sibling_subtrees_and_duplicates_match() {
        assert_eq!(
            integrity("<b><i>x</i><u>y</u></b>", "<b><u>Y</u><i>X</i></b>"),
            PairedTagIntegrity::Faithful
        );
        assert_eq!(
            integrity("<i>a</i><i>b</i>", "<i>B</i><i>A</i>"),
            PairedTagIntegrity::Faithful
        );
        assert_eq!(
            integrity("<b><i>1</i><i>2</i></b>", "<b><i>2</i><i>1</i></b>"),
            PairedTagIntegrity::Faithful
        );
    }

    #[test]
    fn flattening_swapping_or_losing_nesting_is_damage() {
        // A nested pair flattened into siblings: the tokens survive, but i is
        // no longer b's child.
        assert_eq!(
            integrity("<b><i>x</i></b>", "<b>x</b><i>x</i>"),
            PairedTagIntegrity::Damaged
        );
        assert_eq!(
            integrity("<b><i>x</i></b>", "<i><b>x</b></i>"),
            PairedTagIntegrity::Damaged
        );
        assert_eq!(
            integrity("<b><i>x</i></b>", "<b>x</b>"),
            PairedTagIntegrity::Damaged
        );
        assert_eq!(
            integrity("<b><b>x</b></b>", "<b>x</b><b>y</b>"),
            PairedTagIntegrity::Damaged
        );
    }

    #[test]
    fn a_complete_source_rejects_duplicate_and_extra_parent_subtrees() {
        // Two annotated pairs, with a third whole pair copied into the answer.
        assert_eq!(
            integrity(
                "<te><color>a</color></te><te><color>b</color></te>",
                "<te><color>a</color></te><te><color>b</color></te><te><color>c</color></te>"
            ),
            PairedTagIntegrity::Damaged
        );
        // The same subtree with one more parent around it.
        assert_eq!(
            integrity("<b><i>x</i></b>", "<u><b><i>x</i></b></u>"),
            PairedTagIntegrity::Damaged
        );
        // A root pair moved under an existing parent: every subtree shape still
        // exists once, but the parent ownership changed.
        assert_eq!(
            integrity(
                "<x><b><i>1</i></b></x><b><i>2</i></b>",
                "<x><b><i>1</i></b><b><i>2</i></b></x>"
            ),
            PairedTagIntegrity::Damaged
        );
    }

    #[test]
    fn a_complete_source_rejects_extra_dangling_tags() {
        assert_eq!(
            integrity("<b>x</b>", "<b>x</b><b>"),
            PairedTagIntegrity::Damaged
        );
        assert_eq!(
            integrity("<b>x</b>", "<b>x</b></b>"),
            PairedTagIntegrity::Damaged
        );
    }

    #[test]
    fn translated_ordinary_angle_brackets_are_not_extra_tags() {
        // A Chinese bracket translated into ASCII text reads as a tag to the
        // scanner; it is ordinary source text, not markup.
        assert_eq!(
            integrity("<te>x</te><花瓣评分：五颗星>", "<te>x</te><Petal Rating: Five Stars>"),
            PairedTagIntegrity::Faithful
        );
        // The skip happens before pairing: an ordinary bracket nested in a
        // valid pair must not break that pair.
        assert_eq!(
            integrity(
                "<color=Red>获得<星辉></color>",
                "<color=Red>Obtain <Starlight></color>"
            ),
            PairedTagIntegrity::Faithful
        );
        // The reverse orientation: the source carries the ordinary bracket and
        // the answer drops the enclosing pair. The pair is still provable ...
        assert_eq!(
            integrity("<color=Red>Obtain <Starlight></color>", "获得<星辉>"),
            PairedTagIntegrity::Damaged
        );
        // ... and keeping it is faithful ...
        assert_eq!(
            integrity(
                "<color=Red>Obtain <Starlight></color>",
                "获得<color=Red><星辉></color>"
            ),
            PairedTagIntegrity::Faithful
        );
        // ... while an ordinary source word must not downgrade the tree to a
        // subset that accepts a duplicated provable pair.
        assert_eq!(
            integrity("<b>x</b><Starlight>", "<b>甲</b><b>甲</b><星辉>"),
            PairedTagIntegrity::Damaged
        );
        // A marker kept on both sides with no closer on either side cancels
        // one-for-one instead of hiding the enclosing pair ...
        assert_eq!(
            integrity("<color=Red>Check <HP></color>", "检查<HP>"),
            PairedTagIntegrity::Damaged
        );
        assert_eq!(
            integrity(
                "<color=Red>Check <HP></color>",
                "检查<color=Red><HP></color>"
            ),
            PairedTagIntegrity::Faithful
        );
        // ... an unmatched target marker is surplus ...
        assert_eq!(
            integrity(
                "<color=Red>Check <HP></color>",
                "检查<color=Red><HP><HP></color>"
            ),
            PairedTagIntegrity::Damaged
        );
        // ... and more source markers than target ones keep the enclosing pair.
        assert_eq!(
            integrity(
                "<color=Red>Check <HP><HP></color>",
                "检查<color=Red><HP></color>"
            ),
            PairedTagIntegrity::Faithful
        );
        // A same-name dangling tag is still damage beside an ordinary bracket.
        assert_eq!(
            integrity("<b>x</b><花瓣：星>", "<b>x</b><b><Petal: Star>"),
            PairedTagIntegrity::Damaged
        );
        // An extra closer is never explained by ordinary brackets.
        assert_eq!(
            integrity("<b>x</b><花瓣：星>", "<b>x</b><Petal: Star></b>"),
            PairedTagIntegrity::Damaged
        );
        // One ordinary bracket explains at most one invented opener.
        assert_eq!(
            integrity("<te>x</te><花瓣：星>", "<te>x</te><Petal: Star><Extra>"),
            PairedTagIntegrity::Damaged
        );
    }

    #[test]
    fn fragments_do_not_report_unclosed_source_tags() {
        // The source opens b but cannot close it; i is the only provable pair,
        // and the target closing b is an unprovable extra.
        assert_eq!(
            integrity("<b><i>x</i>", "<b><i>x</i></b>"),
            PairedTagIntegrity::Faithful
        );
        assert_eq!(
            integrity("<b>half a pair", "anything"),
            PairedTagIntegrity::NoPairedSource
        );
        // Reassembled, the same source proves b, and losing it is damage.
        assert_eq!(
            integrity("<b>half</b>", "half"),
            PairedTagIntegrity::Damaged
        );
    }

    #[test]
    fn attributes_are_exact_except_the_ano_reading() {
        assert_eq!(
            integrity("<te href=1 alt=2>x</te>", "<te alt=2 href=1>x</te>"),
            PairedTagIntegrity::Damaged
        );
        assert_eq!(
            integrity("<te href=1>x</te>", "<te href = 1>x</te>"),
            PairedTagIntegrity::Damaged
        );
        assert_eq!(
            integrity("<te href=\"1\">x</te>", "<te href=1>x</te>"),
            PairedTagIntegrity::Damaged
        );
        assert_eq!(
            integrity("<color=Red>甲</color>", "<color=红>A</color>"),
            PairedTagIntegrity::Damaged
        );
        assert_eq!(
            integrity("<ano=讀音>甲</ano>", "<ano=reading>甲</ano>"),
            PairedTagIntegrity::Faithful
        );
        assert_eq!(
            integrity(
                "<ano=讀音 kind=note>甲</ano>",
                "<ano=reading kind=note>甲</ano>"
            ),
            PairedTagIntegrity::Faithful
        );
        assert_eq!(
            integrity("<ano=讀音>甲</ano>", "<ano=reading kind=note>甲</ano>"),
            PairedTagIntegrity::Damaged
        );
    }

    #[test]
    fn structural_placeholders_are_not_body_tags() {
        let source =
            "__WUWA_HTML_0123456789abcdef_0000__<b>x</b>__WUWA_HTML_0123456789abcdef_0001__";
        let target =
            "__WUWA_HTML_0123456789abcdef_0000__<b>y</b>__WUWA_HTML_0123456789abcdef_0001__";
        assert_eq!(integrity(source, target), PairedTagIntegrity::Faithful);
        assert_eq!(
            integrity(
                source,
                "__WUWA_HTML_0123456789abcdef_0000__y__WUWA_HTML_0123456789abcdef_0001__"
            ),
            PairedTagIntegrity::Damaged
        );
    }

    #[test]
    fn self_closing_tags_are_not_pairs() {
        assert_eq!(
            integrity("<b><br/>x</b>", "<b>x</b>"),
            PairedTagIntegrity::Faithful
        );
    }
}

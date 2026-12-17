//! Paired inline-tag integrity for already-paired translation segments.
//!
//! `structure-check-v1` compares markup tokens as a multiset and checks that
//! each side nests correctly on its own. That misses a draft which keeps every
//! opener and closer but flattens a nested pair into siblings, swaps two
//! nested pairs, or moves a tag to another parent. This determination reuses
//! the same scanner and compares the nesting trees of tags that are provably
//! paired in the source.
//!
//! It deliberately does not replace `structure-check-v1`: it reports one of
//! three states to the translation layer and leaves ordinary placeholders,
//! non-tag angle brackets and unpaired text to the existing checks.

use std::collections::HashMap;

use super::markup::{MarkupToken, attribute_signature, markup_tokens};

/// Outcome of comparing the source's provably paired tags with the target.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum InlineTagIntegrity {
    /// The source has no valid open/close pair, so there is nothing to check.
    NoPairedSource,
    /// Every source pair survives in the target with its attributes, count,
    /// nesting and subtree ownership.
    Match,
    /// At least one source pair is lost, mismatched, duplicated away or
    /// re-nested.
    Damaged,
}

impl InlineTagIntegrity {
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::NoPairedSource => "no_paired_source",
            Self::Match => "match",
            Self::Damaged => "damaged",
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

/// One valid open/close pair.
///
/// A closer matches the nearest still-open tag of its name. When it is not the
/// top of the stack, the openers above it are dropped as an HTML parser drops
/// void or malformed tags, and the pair itself is not recorded: it is not
/// provably valid while another tag is still open inside it. A closer with no
/// opener is ignored, so unpaired text never creates a pair by itself.
fn collect_pairs(tokens: &[MarkupToken]) -> Vec<Pair> {
    let mut open: Vec<OpenTag> = Vec::new();
    let mut open_by_name: HashMap<String, Vec<usize>> = HashMap::new();
    let mut pairs = Vec::new();

    for (index, token) in tokens.iter().enumerate() {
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
            continue;
        };
        let provably_nested = position + 1 == open.len();
        let mut opener = None;
        while open.len() > position {
            let entry = open.pop().expect("the opener stack is not empty");
            if let Some(positions) = open_by_name.get_mut(&entry.name) {
                positions.pop();
            }
            opener = Some(entry);
        }
        if !provably_nested {
            continue;
        }
        let OpenTag {
            token: open_token,
            name,
            attribute_signature,
        } = opener.expect("the matched opener is the last popped entry");
        pairs.push(Pair {
            open_token,
            close_token: index,
            name,
            attribute_signature,
        });
    }
    pairs
}

/// Turn pairs into a forest using interval containment.
///
/// Pairs from `collect_pairs` are laminar (a pair closes everything opened
/// after it), so the nearest enclosing pair is the parent.
fn build_nodes(mut pairs: Vec<Pair>) -> Vec<PairNode> {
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
    for (id, parent) in parents.into_iter().enumerate() {
        if let Some(parent) = parent {
            nodes[parent].children.push(id);
        }
    }
    nodes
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

/// Check whether the target preserves the source's provably paired tags.
///
/// A tag counts only when the source text itself contains its matching closer,
/// so a fragment never reports a pair that a later segment completes: callers
/// validate the reassembled full text for cross-segment tags. Sibling subtrees
/// may reorder, but attributes, duplicate counts, nesting and the parent of
/// every subtree are preserved. `ano`'s annotation value is localizable;
/// every other attribute is compared exactly. Self-closing tags, standalone
/// placeholders, ordinary angle brackets and unpaired text are outside this
/// determination.
///
/// The target may carry additional pairs: this asks whether the source pairs
/// survived, not whether the target invented anything. `structure-check-v1`
/// already reports unexpected markup.
pub fn check_inline_tag_integrity(source: &str, target: &str) -> InlineTagIntegrity {
    let source_pairs = collect_pairs(&markup_tokens(source));
    if source_pairs.is_empty() {
        return InlineTagIntegrity::NoPairedSource;
    }
    let source_nodes = build_nodes(source_pairs);
    let target_nodes = build_nodes(collect_pairs(&markup_tokens(target)));

    let mut intern = HashMap::new();
    let source_ids = subtree_ids(&source_nodes, &mut intern);
    let target_ids = subtree_ids(&target_nodes, &mut intern);

    let mut target_counts: HashMap<u32, usize> = HashMap::new();
    for id in target_ids {
        *target_counts.entry(id).or_insert(0) += 1;
    }
    for id in source_ids {
        let Some(count) = target_counts.get_mut(&id) else {
            return InlineTagIntegrity::Damaged;
        };
        if *count == 0 {
            return InlineTagIntegrity::Damaged;
        }
        *count -= 1;
    }
    InlineTagIntegrity::Match
}

#[cfg(test)]
mod tests {
    use super::*;

    fn integrity(source: &str, target: &str) -> InlineTagIntegrity {
        check_inline_tag_integrity(source, target)
    }

    #[test]
    fn no_valid_source_pair_means_nothing_to_check() {
        for source in [
            "",
            "plain text",
            "{0} and %s and __WUWA_TERM_0123456789abcdef_0000__",
            "a < b and 3 < 4 > 2",
            "<b>unclosed",
            "</b>stray closer",
            "<b><i>x</b></i>",
            "<br/>",
        ] {
            assert_eq!(
                integrity(source, "anything {0} <b>x</b>"),
                InlineTagIntegrity::NoPairedSource,
                "{source}"
            );
        }
    }

    #[test]
    fn identical_and_reordered_sibling_subtrees_match() {
        assert_eq!(
            integrity("<b><i>x</i></b>", "<b><i>y</i></b>"),
            InlineTagIntegrity::Match
        );
        assert_eq!(
            integrity("<b><i>x</i><u>y</u></b>", "<b><u>Y</u><i>X</i></b>"),
            InlineTagIntegrity::Match
        );
        assert_eq!(
            integrity("<i>a</i><i>b</i>", "<i>B</i><i>A</i>"),
            InlineTagIntegrity::Match
        );
        assert_eq!(
            integrity("<b><i>1</i><i>2</i></b>", "<b><i>2</i><i>1</i></b>"),
            InlineTagIntegrity::Match
        );
        // Attribute order and whitespace around `=` are not significant.
        assert_eq!(
            integrity("<te href=1 alt=2>x</te>", "<te alt = 2 href = 1>y</te>"),
            InlineTagIntegrity::Match
        );
    }

    #[test]
    fn ano_annotation_value_is_localizable_but_other_attributes_are_not() {
        assert_eq!(
            integrity("<ano=聲態>生態</ano>", "<ano=ecology>Ecology</ano>"),
            InlineTagIntegrity::Match
        );
        // Real readings contain spaces, even unquoted.
        assert_eq!(
            integrity("<ano=검은 파도>파도</ano>", "<ano=black wave>wave</ano>"),
            InlineTagIntegrity::Match
        );
        assert_eq!(
            integrity("<color=Red>甲</color>", "<color=红>A</color>"),
            InlineTagIntegrity::Damaged
        );
        assert_eq!(
            integrity("<ano=A>甲</ano>", "<ano=B kind=note>甲</ano>"),
            InlineTagIntegrity::Damaged
        );
    }

    #[test]
    fn a_fragment_checks_only_pairs_its_source_can_prove() {
        // The source opens b but cannot close it; i is the only provable pair,
        // and the target closing b is an unprovable extra.
        assert_eq!(
            integrity("<b><i>x</i>", "<b><i>x</i></b>"),
            InlineTagIntegrity::Match
        );
        assert_eq!(
            integrity("<b>half a pair", "anything"),
            InlineTagIntegrity::NoPairedSource
        );
        // In the reassembled text the same source proves b, and losing it is
        // damage.
        assert_eq!(
            integrity("<b>half</b>", "half"),
            InlineTagIntegrity::Damaged
        );
    }

    #[test]
    fn flattening_or_swapping_nesting_is_damage() {
        // A nested pair flattened into siblings: the tokens survive, but i is
        // no longer b's child.
        assert_eq!(
            integrity("<b><i>x</i></b>", "<b>x</b><i>x</i>"),
            InlineTagIntegrity::Damaged
        );
        assert_eq!(
            integrity("<b><i>x</i></b>", "<i><b>x</b></i>"),
            InlineTagIntegrity::Damaged
        );
        assert_eq!(
            integrity("<b><i>x</i></b>", "<b>x</b>"),
            InlineTagIntegrity::Damaged
        );
        assert_eq!(
            integrity("<b><i>1</i><i>2</i></b>", "<b><i>1</i></b><i>2</i>"),
            InlineTagIntegrity::Damaged
        );
    }

    #[test]
    fn duplicate_counts_and_same_name_nesting_are_preserved() {
        assert_eq!(
            integrity("<i>a</i><i>b</i>", "<i>a b</i>"),
            InlineTagIntegrity::Damaged
        );
        assert_eq!(
            integrity("<b><i>a</i></b><i>b</i>", "<b><i>a</i><i>b</i></b>"),
            InlineTagIntegrity::Damaged
        );
        assert_eq!(
            integrity("<b><b>x</b></b>", "<b>x</b><b>y</b>"),
            InlineTagIntegrity::Damaged
        );
        assert_eq!(
            integrity("<b><b>x</b></b>", "<b><b>y</b></b>"),
            InlineTagIntegrity::Match
        );
    }

    #[test]
    fn attributes_are_preserved() {
        assert_eq!(
            integrity("<te href=1>x</te>", "<te href=2>x</te>"),
            InlineTagIntegrity::Damaged
        );
        assert_eq!(
            integrity("<b class=bold>x</b>", "<b>x</b>"),
            InlineTagIntegrity::Damaged
        );
    }

    #[test]
    fn unpaired_target_text_is_not_this_check() {
        assert_eq!(
            integrity("<b>x</b>", "<b>x</b></i>"),
            InlineTagIntegrity::Match
        );
        assert_eq!(
            integrity("<b>x</b>", "<b>x</b>{0}"),
            InlineTagIntegrity::Match
        );
        assert_eq!(
            integrity("<i>x</i>", "<b><i>x</i></b>"),
            InlineTagIntegrity::Match
        );
    }

    #[test]
    fn structural_placeholders_are_not_body_tags() {
        let source =
            "__WUWA_HTML_0123456789abcdef_0000__<b>x</b>__WUWA_HTML_0123456789abcdef_0001__";
        let target =
            "__WUWA_HTML_0123456789abcdef_0000__<b>y</b>__WUWA_HTML_0123456789abcdef_0001__";
        assert_eq!(integrity(source, target), InlineTagIntegrity::Match);
        assert_eq!(
            integrity(
                source,
                "__WUWA_HTML_0123456789abcdef_0000__y__WUWA_HTML_0123456789abcdef_0001__"
            ),
            InlineTagIntegrity::Damaged
        );
    }

    #[test]
    fn self_closing_tags_are_not_pairs() {
        assert_eq!(
            integrity("<b><br/>x</b>", "<b>x</b>"),
            InlineTagIntegrity::Match
        );
    }
}

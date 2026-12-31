//! A review list is a projection of checked places, never an editing permit.
//! The two clients supply ranges and decisions, not either text or the full
//! reports. Unchecked passages can keep a group open but cannot create hits.
use super::*;
use ::aho_corasick::AhoCorasick;
use unicode_normalization::{IsNormalized, UnicodeNormalization, is_nfkc_quick};

#[derive(Deserialize)]
pub(super) struct Terms {
    english: bool,
    places: Vec<Place>,
    unchecked: Vec<(usize, Span)>,
}

#[derive(Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
enum Verdict {
    VerifiedConstraint,
    ConfirmedConflict,
    NeedsReview,
    NotEvaluated,
}

#[derive(Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
enum State {
    Current,
    Saved,
    Stale,
}

#[derive(Deserialize)]
struct Place {
    source: Span,
    target: Option<Span>,
    verdict: Verdict,
    state: State,
    confirmed: Option<bool>,
    // Only complete English candidate sets: (candidate id, official English).
    candidates: Option<Vec<[String; 2]>>,
}

impl Place {
    fn attention(&self) -> &'static str {
        if self.state == State::Saved && self.verdict == Verdict::ConfirmedConflict {
            return "conflict";
        }
        if self.state != State::Current || self.confirmed == Some(false) {
            return "pending";
        }
        if self.confirmed == Some(true) {
            return "settled";
        }
        match self.verdict {
            Verdict::ConfirmedConflict => "conflict",
            Verdict::NeedsReview => "pending",
            Verdict::NotEvaluated => "not_evaluated",
            Verdict::VerifiedConstraint => "ok",
        }
    }

    // Core admits these suffixes against the official form. Do not try to
    // stem arbitrary text (Echoes -> Echoe, Series -> Sery), combine scripts,
    // or infer a singular from an incomplete set of homographs.
    fn official(&self, name: &str) -> Option<(String, Vec<&str>)> {
        let entries = self.candidates.as_ref()?;
        let base = normalize(entries.first()?[1].clone(), true);
        if !matches!(name.strip_prefix(&base), Some("" | "s" | "es")) || base.is_empty() {
            return None;
        }
        let mut ids = Vec::with_capacity(entries.len());
        for [id, en] in entries {
            if id.is_empty() || en != &entries[0][1] {
                return None;
            }
            ids.push(id.as_str());
        }
        ids.sort_unstable();
        ids.dedup();
        Some((base, ids))
    }
}

fn normalize(mut s: String, english: bool) -> String {
    // Plain English and Han text with ideographic punctuation is already
    // NFKC and only its ASCII bytes have case. Any other scalar (including
    // combining marks or fullwidth forms) sends the entire string through
    // the Unicode path so normalization never breaks a combining sequence.
    let plain = s.is_ascii()
        || s.chars().all(|c| {
            c.is_ascii() || crate::gating::is_cjk(c) || matches!(c, '\u{3001}'..='\u{3029}')
        });
    if !plain && is_nfkc_quick(s.chars()) != IsNormalized::Yes {
        s = s.nfkc().collect();
    }
    if english {
        if !plain && !s.is_ascii() {
            return s.to_lowercase();
        }
        s.make_ascii_lowercase();
    }
    s
}

#[derive(Default, Serialize)]
pub(super) struct Group {
    members: Vec<Member>,
    status: &'static str,
    pending: usize,
    unevaluated: usize,
    saved: usize,
    unchecked: Vec<usize>,
}

#[derive(Serialize)]
struct Member {
    index: usize,
    attention: &'static str,
    key: String,
    passage: Option<Span>,
}

impl Terms {
    pub(super) fn project(&self, doc: &Document, items: Units) -> Result<Vec<Group>> {
        let mut spellings = HashMap::new();
        let mut names = Vec::with_capacity(self.places.len());
        for p in &self.places {
            if !fits(&doc.source, p.source) || p.target.is_some_and(|t| !fits(&doc.target, t)) {
                return Err(INVALID.into());
            }
            let name = normalize(text(&doc.source, p.source), self.english);
            let proof = if self.english {
                p.official(&name)
            } else {
                None
            };
            // Identical spellings always stay together. A disagreement for
            // that spelling rules out combining it with another spelling.
            spellings
                .entry(name.clone())
                .and_modify(|old| {
                    if *old != proof {
                        *old = None;
                    }
                })
                .or_insert(proof);
            names.push(name);
        }
        let mut groups = Vec::new();
        let mut positions = HashMap::new();
        let mut patterns = Vec::new();
        let mut order: Vec<_> = (0..names.len()).collect();
        order.sort_by_key(|&i| self.places[i].source);
        for i in order {
            let name = &names[i];
            let p = &self.places[i];
            let proof = spellings[name].as_ref();
            let key = proof.map_or((name, None), |(base, ids)| (base, Some(ids)));
            let g = *positions.entry(key).or_insert_with(|| {
                groups.push(Group::default());
                if !self.unchecked.is_empty() {
                    patterns.push((key.0, groups.len() - 1));
                }
                groups.len() - 1
            });
            let group = &mut groups[g];
            let units = items.range(p.source);
            let unit = (units.len() == 1).then(|| items.at(units.start));
            let (key, passage) = match unit {
                Some(u) if includes(u.s, p.source) => {
                    let [a, b] = p.source;
                    let key = format!("{}:{}:{}", u.record.id, a - u.s[0], b - u.s[0]);
                    let passage = if p.target.is_none() && u.trust() {
                        u.t.and_then(|span| core(&doc.target, span))
                    } else {
                        None
                    };
                    (key, passage)
                }
                _ => (format!("{}:{}", p.source[0], p.source[1]), None),
            };
            let attention = p.attention();
            group.pending += usize::from(matches!(attention, "pending" | "conflict"));
            group.unevaluated += usize::from(attention == "not_evaluated");
            group.saved += usize::from(p.state == State::Saved);
            group.members.push(Member {
                index: i,
                key,
                passage,
                attention,
            });
        }
        if !patterns.is_empty() {
            let terms = AhoCorasick::builder()
                .kind(Some(::aho_corasick::AhoCorasickKind::ContiguousNFA))
                .build(patterns.iter().map(|(s, _)| s.as_str()))
                .map_err(|_| INVALID)?;
            for &(index, span) in &self.unchecked {
                if !fits(&doc.source, span) {
                    return Err(INVALID.into());
                }
                let core = normalize(text(&doc.source, span), self.english);
                for hit in terms.find_overlapping_iter(&core) {
                    let missing = &mut groups[patterns[hit.pattern().as_usize()].1].unchecked;
                    if missing.last() != Some(&index)
                        && (!self.english || whole_word(&core, hit.start(), hit.end()))
                    {
                        missing.push(index);
                    }
                }
            }
        }
        for g in &mut groups {
            let mut first = None;
            let mut different = false;
            let mut unresolved = false;
            for m in &g.members {
                let p = &self.places[m.index];
                if p.verdict != Verdict::NotEvaluated {
                    let rendering = p.target.map(|[a, b]| doc.target.slice(a..b));
                    if let Some(other) = &first {
                        different |= other != &rendering;
                    } else {
                        first = Some(rendering);
                    }
                    unresolved |= p.confirmed != Some(true);
                }
            }
            g.status = if (different && unresolved)
                || g.members.iter().any(|m| m.attention == "conflict")
            {
                "inconsistent"
            } else if g.pending > 0 || !g.unchecked.is_empty() {
                "pending"
            } else if g.unevaluated > 0 {
                "not_evaluated"
            } else {
                "confirmed"
            };
        }
        groups.sort_by_key(|g| match g.status {
            "inconsistent" => 0,
            "pending" => 1,
            "not_evaluated" => 2,
            _ => 3,
        });
        Ok(groups)
    }
}

fn whole_word(body: &str, start: usize, end: usize) -> bool {
    let after = &body[end..];
    !body[..start]
        .chars()
        .next_back()
        .is_some_and(char::is_alphanumeric)
        && ["", "s", "es"].iter().any(|&suffix| {
            after
                .strip_prefix(suffix)
                .is_some_and(|s| !s.chars().next().is_some_and(char::is_alphanumeric))
        })
}

#[test]
fn review_normalization_agrees_with_unicode_for_mixed_scripts() {
    let plain: String = ('\0'..='\u{7f}')
        .chain('\u{3001}'..='\u{3029}')
        .chain('\u{3400}'..='\u{9fff}')
        .collect();
    for input in [
        plain.as_str(),
        "Écho E\u{301}cho ÉＣＨＯ ㈠",
        "Rover、漂泊者。",
    ] {
        let expected: String = input.nfkc().collect();
        assert_eq!(normalize(input.into(), false), expected);
        assert_eq!(normalize(input.into(), true), expected.to_lowercase());
    }
}

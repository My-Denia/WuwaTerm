//! Reusable consistency-review session: one parsed snapshot and one computed
//! analysis, kept alive across repeated scans and plans.
//!
//! The stateless endpoints stay the contract of record; this type only avoids
//! re-sending the snapshot across the FFI boundary and re-running
//! `scan::analyze` on every plan.

use super::plan::{self, SessionRequest};
use super::scan::{self, Analysis};
use super::{
    Direction, Pair, REQUEST_BYTES, Rule, ScanOptions, Segment, Snapshot, envelope, parse_request,
};
use serde::Deserialize;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Rules {
    direction: Direction,
    terms: Vec<Rule>,
    official_pairs: Vec<Pair>,
}

pub struct LqaSession {
    doc: Snapshot,
    analysis: Analysis,
}

impl LqaSession {
    /// Parse a snapshot and run the analysis once.
    ///
    /// The request is the same strict snapshot object the stateless scan
    /// accepts, without the optional review details.
    pub fn open(input: &str) -> Result<Self, &'static str> {
        Self::analyzed(parse_request(input)?)
    }

    /// Open directly over the trusted pairs of an immutable manuscript.
    /// Only the rules cross the binding. Use the UTF-8 payload size here,
    /// since there is no serialized snapshot.
    pub(crate) fn from_units(
        input: &str,
        units: impl Iterator<Item = (String, String, bool)>,
    ) -> Result<Self, &'static str> {
        let Rules {
            direction,
            terms,
            official_pairs,
        } = parse_request(input)?;
        let mut remaining = REQUEST_BYTES - input.len();
        let mut segments = Vec::new();
        for (mut source, mut target, protected) in units {
            remaining = remaining
                .checked_sub(source.len() + target.len())
                .ok_or("request_limit")?;
            source.retain(|c| c != '\0');
            target.retain(|c| c != '\0');
            segments.push(Segment {
                source,
                target,
                protected,
                ignored: false,
            });
        }
        Self::analyzed(Snapshot {
            direction,
            segments,
            terms,
            official_pairs,
            truncated: false,
        })
    }

    fn analyzed(doc: Snapshot) -> Result<Self, &'static str> {
        let analysis = scan::analyze(&doc)?;
        Ok(Self { doc, analysis })
    }

    /// Project the requested details from the cached analysis.
    pub fn scan_json(&self, input: &str) -> String {
        envelope(parse_request::<ScanOptions>(input).map(|options| {
            self.analysis
                .report
                .clone()
                .details(&self.doc, &self.analysis.local, options)
        }))
    }

    /// Plan against the cached analysis. Accepts
    /// `{ source, replacement, segment_indices, omit_expected_target? }`.
    pub fn plan_json(&self, input: &str) -> String {
        envelope(
            parse_request::<SessionRequest>(input)
                .and_then(|req| plan::plan_session(&self.doc, &self.analysis, req)),
        )
    }
}

//! Reusable consistency-review session: one parsed snapshot and one computed
//! analysis, kept alive across repeated scans and plans.
//!
//! The stateless endpoints stay the contract of record; this type only avoids
//! re-sending the snapshot across the FFI boundary and re-running
//! `scan::analyze` on every plan.

use super::plan::{self, SessionRequest};
use super::scan::{self, Analysis};
use super::{ScanOptions, Snapshot, envelope, parse_request};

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

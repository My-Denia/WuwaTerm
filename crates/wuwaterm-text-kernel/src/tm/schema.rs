use serde::{Deserialize, Deserializer, Serialize};
use std::collections::HashSet;

use super::{INVALID, TmResult, strict, tm_entry_identity};

pub const FORMAT: &str = "wuwaterm-tm-v1";
pub const MAX_BYTES: usize = 8 * 1_048_576;
pub const MAX_ENTRIES: usize = 10_000;
pub(super) const MAX_USES: u32 = 2_147_483_647;

#[derive(Clone, Copy, Debug, Deserialize, Serialize, Eq, PartialEq, Hash)]
#[serde(rename_all = "lowercase", try_from = "String")]
pub enum Direction {
    En,
    Zh,
}

impl TryFrom<String> for Direction {
    type Error = &'static str;

    fn try_from(s: String) -> TmResult<Self> {
        match s.as_str() {
            "en" => Ok(Self::En),
            "zh" => Ok(Self::Zh),
            _ => Err(INVALID),
        }
    }
}

#[derive(Clone, Copy, Debug, Default, Serialize, Eq, PartialEq)]
#[serde(rename_all = "snake_case")]
pub enum Origin {
    #[default]
    HumanConfirmed,
    ImportedConfirmed,
}

pub(super) fn origin<'de, D: Deserializer<'de>>(de: D) -> Result<Origin, D::Error> {
    match String::deserialize(de).as_deref() {
        Ok("human_confirmed") => Ok(Origin::HumanConfirmed),
        Ok("imported_confirmed") => Ok(Origin::ImportedConfirmed),
        _ => Err(serde::de::Error::custom("tm_unconfirmed_origin")),
    }
}

// Nullable fields are mandatory on disk, unlike optional confirmation fields.
fn nullable<'de, D: Deserializer<'de>>(de: D) -> Result<Option<String>, D::Error> {
    Option::deserialize(de)
}

/// Declaration order is the portable field order in ADR 0023.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub struct Entry {
    pub direction: Direction,
    pub source_text: String,
    pub target_text: String,
    #[serde(deserialize_with = "nullable")]
    pub prev_source_hash: Option<String>,
    #[serde(deserialize_with = "nullable")]
    pub next_source_hash: Option<String>,
    #[serde(deserialize_with = "origin")]
    pub origin: Origin,
    #[serde(deserialize_with = "nullable")]
    pub terms_db_revision: Option<String>,
    #[serde(deserialize_with = "nullable")]
    pub game_version: Option<String>,
    pub note: String,
    pub use_count: u32,
    pub created_at: String,
    pub updated_at: String,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct TmFile {
    pub format: String,
    pub schema_version: u8,
    pub exported_at: String,
    pub entries: Vec<Entry>,
}

pub(super) fn text(value: &str, max: usize) -> bool {
    value.chars().count() <= max
        && !value
            .chars()
            .any(|c| c.is_control() && !matches!(c, '\t' | '\n' | '\r'))
}

pub(super) fn segment(value: &str) -> bool {
    text(value, 2000) && !value.trim().is_empty()
}

pub(super) fn revision(value: &Option<String>) -> bool {
    value.as_ref().is_none_or(|s| !s.is_empty() && text(s, 128))
}

fn hash(value: &Option<String>) -> bool {
    value.as_ref().is_none_or(|s| {
        s.len() == 64
            && s.bytes()
                .all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase())
    })
}

// All accepted timestamps use UTC. Fixed-width seconds and a decimal
// fraction with trailing zeros removed compare exactly, even at nanoseconds.
pub(super) fn instant(value: &str) -> &str {
    let utc = value.trim_end_matches('Z');
    if utc.contains('.') {
        utc.trim_end_matches('0').trim_end_matches('.')
    } else {
        utc
    }
}

pub(super) fn timestamp(value: &str) -> bool {
    let Some(utc) = value.strip_suffix('Z') else {
        return false;
    };
    let (base, fraction) = utc.split_once('.').unwrap_or((utc, "0"));
    if !(1..=9).contains(&fraction.len())
        || !fraction.bytes().all(|b| b.is_ascii_digit())
        || base.len() != 19
        || !base.bytes().zip(b"0000-00-00T00:00:00").all(|(b, &p)| {
            if p == b'0' {
                b.is_ascii_digit()
            } else {
                b == p
            }
        })
    {
        return false;
    }
    let year: u32 = base[..4].parse().unwrap();
    let days = match &base[5..7] {
        "02" if year % 4 == 0 && (year % 100 != 0 || year % 400 == 0) => "29",
        "02" => "28",
        "04" | "06" | "09" | "11" => "30",
        "01" | "03" | "05" | "07" | "08" | "10" | "12" => "31",
        _ => return false,
    };
    &base[8..10] >= "01"
        && &base[8..10] <= days
        && &base[11..13] < "24"
        && &base[14..16] < "60"
        && &base[17..19] < "60"
}

impl Entry {
    pub(super) fn validate(&self) -> TmResult<()> {
        if !segment(&self.source_text)
            || !segment(&self.target_text)
            || !hash(&self.prev_source_hash)
            || !hash(&self.next_source_hash)
            || !revision(&self.terms_db_revision)
            || !revision(&self.game_version)
            || !text(&self.note, 160)
            || self.use_count > MAX_USES
            || !timestamp(&self.created_at)
            || !timestamp(&self.updated_at)
        {
            return Err(INVALID);
        }
        Ok(())
    }
}

pub(super) fn validate_entries(entries: &[Entry]) -> TmResult<()> {
    if entries.len() > MAX_ENTRIES {
        return Err("tm_too_many_entries");
    }
    let mut seen = HashSet::with_capacity(entries.len());
    for e in entries {
        e.validate()?;
        if !seen.insert(tm_entry_identity(e)) {
            return Err(INVALID);
        }
    }
    Ok(())
}

impl TmFile {
    pub(super) fn validate(&self) -> TmResult<()> {
        if self.format != FORMAT || self.schema_version != 1 || !timestamp(&self.exported_at) {
            return Err(INVALID);
        }
        validate_entries(&self.entries)
    }

    pub(super) fn encode(&self) -> TmResult<String> {
        let mut output = serde_json::to_string_pretty(self).map_err(|_| INVALID)?;
        output.push('\n');
        if output.len() > MAX_BYTES {
            return Err("tm_too_large");
        }
        Ok(output)
    }
}

pub fn parse_tm_file(bytes: &[u8]) -> TmResult<TmFile> {
    if bytes.len() > MAX_BYTES {
        return Err("tm_too_large");
    }
    let file: TmFile = strict::decode(std::str::from_utf8(bytes).map_err(|_| "tm_not_json")?)?;
    file.validate()?;
    // Compact input can still be too large to export after pretty printing.
    file.encode()?;
    Ok(file)
}

/// Keep caller order intact: it breaks lookup ties across round trips.
pub fn format_tm_file(file: TmFile) -> TmResult<String> {
    file.validate()?;
    file.encode()
}

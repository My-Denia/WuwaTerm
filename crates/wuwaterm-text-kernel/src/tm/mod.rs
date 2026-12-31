//! Portable, confirmed-only personal translation memory (ADR 0023).
//! Callers supply the clock and own all persistence and model interaction.
mod few_shot;
mod matching;
mod mutation;
mod schema;
mod strict;

use crate::formats::sha256::sha256_hex;
use crate::text_spans::is_py_isspace;
use serde::{Deserialize, Serialize};
use serde_json::json;

pub use mutation::{
    Candidate, apply_confirmation_update, merge_entry_batches, merge_entry_pair,
    validate_confirm_candidate,
};
pub use schema::{
    Direction, Entry, FORMAT, MAX_BYTES, MAX_ENTRIES, Origin, TmFile, format_tm_file, parse_tm_file,
};

pub type TmResult<T> = Result<T, &'static str>;
const INVALID: &str = "tm_invalid_content";

pub fn source_hash(source: &str) -> String {
    sha256_hex(source.as_bytes())
}

pub fn context_hash(source: Option<&str>) -> Option<String> {
    source.filter(|s| !s.trim().is_empty()).map(source_hash)
}

// Unicode default full folding (CaseFolding.txt C + F). Stable Rust's
// unconditional upper → lower mappings expand ligatures and final sigma.
// Dotless i, capital sharp S and Cherokee differ from that composition.
fn casefold(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    for c in text.chars() {
        match c {
            'ı' => out.push(c),
            'ẞ' => out.push_str("ss"),
            '\u{13a0}'..='\u{13ff}' | '\u{ab70}'..='\u{abbf}' => out.extend(c.to_uppercase()),
            c if c.is_ascii() => out.push(c.to_ascii_lowercase()),
            _ => out.extend(c.to_uppercase().flat_map(char::to_lowercase)),
        }
    }
    out
}

pub fn normalize_source(text: &str) -> String {
    casefold(
        &text
            .split(is_py_isspace)
            .filter(|s| !s.is_empty())
            .collect::<Vec<_>>()
            .join(" "),
    )
}

/// The NUL sentinel is an internal lookup key, never portable entry text.
pub fn numeric_mask(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    let mut digits = false;
    for c in text.chars() {
        if !c.is_ascii_digit() {
            out.push(c);
        } else if !digits {
            out.push('\0');
        }
        digits = c.is_ascii_digit();
    }
    out
}

pub fn tm_entry_identity(entry: &Entry) -> String {
    let direction = match entry.direction {
        Direction::En => "en",
        Direction::Zh => "zh",
    };
    format!(
        "{}\0{}\0{}\0{}\0{}",
        direction,
        source_hash(&entry.source_text),
        entry.prev_source_hash.as_deref().unwrap_or(""),
        entry.next_source_hash.as_deref().unwrap_or(""),
        entry.target_text
    )
}

#[derive(Deserialize)]
#[serde(tag = "op", rename_all = "snake_case", deny_unknown_fields)]
enum Request {
    Parse {
        raw: String,
    },
    Format {
        file: TmFile,
    },
    Keys {
        source: String,
    },
    Identity {
        entry: Entry,
    },
    MergePair {
        existing: Entry,
        incoming: Entry,
    },
    Merge {
        file: TmFile,
        incoming: Vec<Entry>,
    },
    ConfirmEntry {
        existing: Option<Entry>,
        candidate: Candidate,
        stamp: String,
    },
    Confirm {
        file: TmFile,
        candidate: Candidate,
        stamp: String,
    },
    Lookup {
        entries: Vec<Entry>,
        queries: Vec<matching::Query>,
    },
    FewShot {
        entries: Vec<Entry>,
        queries: Vec<matching::Query>,
        #[serde(default)]
        config: few_shot::Config,
    },
}

fn success(data: impl Serialize) -> TmResult<String> {
    #[derive(Serialize)]
    struct Response<T> {
        ok: bool,
        data: T,
    }
    serde_json::to_string(&Response { ok: true, data }).map_err(|_| INVALID)
}

fn execute(input: &str) -> TmResult<String> {
    match strict::decode(input)? {
        Request::Parse { raw } => success(parse_tm_file(raw.as_bytes())?),
        Request::Format { file } => success(format_tm_file(file)?),
        Request::Keys { source } => success(json!({
            "source_hash": source_hash(&source), "context_hash": context_hash(Some(&source)),
            "source_norm": normalize_source(&source), "source_masked": numeric_mask(&source),
        })),
        Request::Identity { entry } => {
            entry.validate()?;
            success(tm_entry_identity(&entry))
        }
        Request::MergePair { existing, incoming } => success(merge_entry_pair(existing, incoming)?),
        Request::Merge { file, incoming } => success(merge_entry_batches(file, incoming)?),
        Request::ConfirmEntry {
            existing,
            candidate,
            stamp,
        } => success(apply_confirmation_update(
            existing.as_ref(),
            &candidate,
            &stamp,
        )?),
        Request::Confirm {
            file,
            candidate,
            stamp,
        } => success(mutation::confirm(file, &candidate, &stamp)?),
        Request::Lookup { entries, queries } => {
            schema::validate_entries(&entries)?;
            success(matching::lookup(&entries, &queries)?)
        }
        Request::FewShot {
            entries,
            queries,
            config,
        } => {
            schema::validate_entries(&entries)?;
            success(few_shot::select(&entries, &queries, config)?)
        }
    }
}

/// JSON envelope shared by PyO3 and WASM. Errors only carry stable codes.
pub fn dispatch(input: &str) -> String {
    execute(input).unwrap_or_else(|code| json!({"ok": false, "error": {"code": code}}).to_string())
}

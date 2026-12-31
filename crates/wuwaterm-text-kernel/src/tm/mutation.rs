use super::schema::{MAX_USES, instant, origin, revision, segment, text, timestamp};
use super::{
    Direction, Entry, INVALID, MAX_ENTRIES, Origin, TmFile, TmResult, context_hash,
    tm_entry_identity,
};
use serde::{Deserialize, Deserializer};
use std::collections::HashMap;

fn strongest(a: Origin, b: Origin) -> Origin {
    if a == Origin::HumanConfirmed || b == Origin::HumanConfirmed {
        Origin::HumanConfirmed
    } else {
        Origin::ImportedConfirmed
    }
}

/// Merge evidence from a single import witness, never individual columns.
pub fn merge_entry_pair(mut local: Entry, other: Entry) -> TmResult<Entry> {
    local.validate()?;
    other.validate()?;
    if tm_entry_identity(&local) != tm_entry_identity(&other) {
        return Err(INVALID);
    }
    merge(&mut local, other);
    Ok(local)
}

fn merge(local: &mut Entry, other: Entry) {
    if (local.terms_db_revision.is_none() && other.terms_db_revision.is_some())
        || (local.terms_db_revision == other.terms_db_revision && local.game_version.is_none())
    {
        local.terms_db_revision = other.terms_db_revision;
        local.game_version = other.game_version;
    }
    local.origin = strongest(local.origin, other.origin);
    local.use_count = local.use_count.max(other.use_count);
    if local.note.is_empty() {
        local.note = other.note;
    }
    if instant(&other.created_at) < instant(&local.created_at) {
        local.created_at = other.created_at;
    }
    if instant(&other.updated_at) > instant(&local.updated_at) {
        local.updated_at = other.updated_at;
    }
}

/// Preserve local order for lookup ties and append new candidates in import order.
pub fn merge_entry_batches(mut file: TmFile, incoming: Vec<Entry>) -> TmResult<TmFile> {
    file.validate()?;
    let mut positions: HashMap<_, _> = file
        .entries
        .iter()
        .enumerate()
        .map(|(i, e)| (tm_entry_identity(e), i))
        .collect();
    for entry in incoming {
        entry.validate()?;
        let id = tm_entry_identity(&entry);
        if let Some(&i) = positions.get(&id) {
            merge(&mut file.entries[i], entry);
        } else {
            if file.entries.len() == MAX_ENTRIES {
                return Err("tm_too_many_entries");
            }
            positions.insert(id, file.entries.len());
            file.entries.push(entry);
        }
    }
    file.encode()?;
    Ok(file)
}

// Omission keeps existing evidence. Explicit null clears the supplied field.
fn supplied<'de, D: Deserializer<'de>>(de: D) -> Result<Option<Option<String>>, D::Error> {
    Option::<String>::deserialize(de).map(Some)
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Candidate {
    direction: Direction,
    source_text: String,
    target_text: String,
    prev_source: Option<String>,
    next_source: Option<String>,
    #[serde(default, deserialize_with = "origin")]
    origin: Origin,
    #[serde(default, deserialize_with = "supplied")]
    terms_db_revision: Option<Option<String>>,
    #[serde(default, deserialize_with = "supplied")]
    game_version: Option<Option<String>>,
    #[serde(default)]
    note: String,
}

pub fn validate_confirm_candidate(c: &Candidate) -> TmResult<()> {
    if !segment(&c.source_text)
        || !segment(&c.target_text)
        || !text(c.note.trim(), 160)
        || !c.prev_source.as_ref().is_none_or(|s| text(s, 2000))
        || !c.next_source.as_ref().is_none_or(|s| text(s, 2000))
        || !c.terms_db_revision.as_ref().is_none_or(revision)
        || !c.game_version.as_ref().is_none_or(revision)
    {
        return Err(INVALID);
    }
    Ok(())
}

fn confirmed(c: &Candidate, stamp: &str) -> TmResult<Entry> {
    validate_confirm_candidate(c)?;
    if !timestamp(stamp) {
        return Err(INVALID);
    }
    Ok(Entry {
        direction: c.direction,
        source_text: c.source_text.clone(),
        target_text: c.target_text.clone(),
        prev_source_hash: context_hash(c.prev_source.as_deref()),
        next_source_hash: context_hash(c.next_source.as_deref()),
        origin: c.origin,
        terms_db_revision: c.terms_db_revision.clone().flatten(),
        game_version: c.game_version.clone().flatten(),
        note: c.note.trim().into(),
        use_count: 1,
        created_at: stamp.into(),
        updated_at: stamp.into(),
    })
}

pub fn apply_confirmation_update(
    existing: Option<&Entry>,
    c: &Candidate,
    stamp: &str,
) -> TmResult<Entry> {
    let mut entry = confirmed(c, stamp)?;
    if let Some(old) = existing {
        old.validate()?;
        if tm_entry_identity(old) != tm_entry_identity(&entry) {
            return Err(INVALID);
        }
        update(&mut entry, old, c);
    }
    Ok(entry)
}

fn update(entry: &mut Entry, old: &Entry, c: &Candidate) {
    entry.origin = strongest(old.origin, entry.origin);
    entry.created_at.clone_from(&old.created_at);
    entry.use_count = (old.use_count + 1).min(MAX_USES);
    if entry.note.is_empty() {
        entry.note.clone_from(&old.note);
    }
    // Repeating the recorded game preserves its witness. A different
    // non-null game cannot inherit the previous revision.
    if c.terms_db_revision.is_none()
        && (entry.game_version.is_none() || entry.game_version == old.game_version)
    {
        entry.terms_db_revision.clone_from(&old.terms_db_revision);
    }
    if c.game_version.is_none() && entry.terms_db_revision == old.terms_db_revision {
        entry.game_version.clone_from(&old.game_version);
    }
}

pub(super) fn confirm(mut file: TmFile, candidate: &Candidate, stamp: &str) -> TmResult<TmFile> {
    file.validate()?;
    let mut new = confirmed(candidate, stamp)?;
    if let Some(old) = file.entries.iter_mut().find(|e| {
        e.direction == new.direction
            && e.source_text == new.source_text
            && e.target_text == new.target_text
            && e.prev_source_hash == new.prev_source_hash
            && e.next_source_hash == new.next_source_hash
    }) {
        update(&mut new, old, candidate);
        *old = new;
    } else {
        if file.entries.len() == MAX_ENTRIES {
            return Err("tm_too_many_entries");
        }
        file.entries.push(new);
    }
    file.exported_at = stamp.into();
    file.encode()?;
    Ok(file)
}

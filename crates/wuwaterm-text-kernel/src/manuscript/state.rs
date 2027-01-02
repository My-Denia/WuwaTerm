//! v3 persists occurrences, not the internal editor or a pair of token tapes.
//! Requests, cuts and clipboard contents are session-local.
//! v1/v2 are accepted here once; there is no legacy writer or editing path.
use super::*;
use sha2::{Digest, Sha256};

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct State {
    version: u8,
    document: String,
    digest: String,
    flags: u8,
    units: Arc<Vec<Unit>>,
    orphans: Arc<Vec<Span>>,
}
pub(super) fn key_ok(key: &str) -> bool {
    key.len() == 32 && key.bytes().all(|c| c.is_ascii_hexdigit())
}
fn id_ok(id: &str) -> bool {
    id.split_once('-').is_some_and(|(prefix, index)| {
        key_ok(prefix)
            && !index.is_empty()
            && index.len() <= 16
            && index.bytes().all(|c| c.is_ascii_hexdigit())
    })
}
pub(super) fn body_hash(bodies: [ropey::RopeSlice<'_>; 2]) -> Sha256 {
    let mut hash = Sha256::new();
    for body in bodies {
        hash.update((body.len_bytes() as u64).to_le_bytes());
        for chunk in body.chunks() {
            hash.update(chunk.as_bytes())
        }
    }
    hash
}
pub(super) fn digest(s: &Rope, t: &Rope) -> String {
    format!("{:x}", body_hash([s.slice(..), t.slice(..)]).finalize())
}

fn hash_bytes(hash: &mut Sha256, bytes: &[u8]) {
    hash.update((bytes.len() as u64).to_le_bytes());
    hash.update(bytes);
}

fn hash_opt_str(hash: &mut Sha256, value: Option<&str>) {
    match value {
        None => hash.update([0u8]),
        Some(text) => {
            hash.update([1u8]);
            hash_bytes(hash, text.as_bytes());
        }
    }
}

fn record_persisted_eq(a: &Record, b: &Record) -> bool {
    a.id == b.id
        && a.origin == b.origin
        && a.confirmed == b.confirmed
        && a.before == b.before
        && a.draft == b.draft
        && a.refs == b.refs
}

pub(super) fn unit_persisted_eq(a: &Unit, b: &Unit) -> bool {
    a.s == b.s
        && a.t == b.t
        && (Arc::ptr_eq(&a.record, &b.record) || record_persisted_eq(&a.record, &b.record))
}

impl Document {
    /// Exact equality on the persisted v3 state hashed by `state_digest()`.
    /// Session-only fields (`tickets`, `detached`, `cut`, `insertion`, `receipt`,
    /// `correction_from`, `answer`) are ignored.
    pub(super) fn persisted_eq(&self, other: &Self, text_definitely_same: bool) -> bool {
        if self.inferred != other.inferred
            || self.id != other.id
            || self.units.len() != other.units.len()
            || (!Arc::ptr_eq(&self.orphans, &other.orphans) && *self.orphans != *other.orphans)
        {
            return false;
        }
        if !text_definitely_same
            && (self.source.len_bytes() != other.source.len_bytes()
                || self.target.len_bytes() != other.target.len_bytes()
                || self.source != other.source
                || self.target != other.target)
        {
            return false;
        }
        if Arc::ptr_eq(&self.units, &other.units) && self.gaps == other.gaps {
            return true;
        }
        self.iter()
            .zip(other.iter())
            .all(|(a, b)| unit_persisted_eq(&a, &b))
    }

    /// Lightweight fingerprint combining the cached `body_digest` with the
    /// materialized v3 state metadata (document id, flags, units and orphans).
    /// Avoids re-hashing the Ropes when only unit metadata changed and avoids
    /// allocating a full serialized state JSON string.
    pub(super) fn state_digest(&self) -> String {
        let mut hash = Sha256::new();
        hash.update(b"wuwaterm-state-v3\0");
        hash.update(self.body_digest().as_bytes());
        hash_bytes(&mut hash, self.id.as_bytes());
        hash.update([if self.inferred { 4u8 } else { 0u8 }]);
        hash.update((self.units.len() as u64).to_le_bytes());
        for u in self.iter() {
            hash.update((u.s[0] as u64).to_le_bytes());
            hash.update((u.s[1] as u64).to_le_bytes());
            match u.t {
                None => hash.update([0u8]),
                Some([a, b]) => {
                    hash.update([1u8]);
                    hash.update((a as u64).to_le_bytes());
                    hash.update((b as u64).to_le_bytes());
                }
            }
            let r = &u.record;
            hash_bytes(&mut hash, r.id.as_bytes());
            hash.update([r.origin as u8]);
            hash.update([match r.confirmed {
                None => 0u8,
                Some(Direction::ToEnglish) => 1u8,
                Some(Direction::ToChinese) => 2u8,
            }]);
            hash_opt_str(&mut hash, r.before.as_deref());
            hash_opt_str(&mut hash, r.draft.as_deref());
            hash.update((r.refs.len() as u64).to_le_bytes());
            for item in &r.refs {
                hash_bytes(&mut hash, item.kind.as_bytes());
                hash_bytes(&mut hash, item.source.as_bytes());
                hash_bytes(&mut hash, item.target.as_bytes());
            }
        }
        hash.update((self.orphans.len() as u64).to_le_bytes());
        for &[a, b] in self.orphans.iter() {
            hash.update((a as u64).to_le_bytes());
            hash.update((b as u64).to_le_bytes());
        }
        format!("{:x}", hash.finalize())
    }

    pub(super) fn save(&self, draft: bool) -> Result<String> {
        let mut units = self.units.clone();
        let trim = !draft && units.iter().any(Unit::stale);
        if trim {
            for u in Arc::make_mut(&mut units) {
                if !draft && u.stale() {
                    let r = Arc::make_mut(&mut u.record);
                    r.before = Some(String::new());
                    r.refs.clear();
                }
            }
        }
        let state = State {
            version: 3,
            document: self.id.to_string(),
            digest: self.body_digest().to_string(),
            flags: if self.inferred { 4 } else { 0 },
            units,
            orphans: self.orphans.clone(),
        };
        serde_json::to_string(&state).map_err(|e| e.to_string())
    }

    pub(super) fn read(&mut self, value: Value) -> Result<()> {
        if value["version"] != 3 {
            return self.legacy(serde_json::from_value(value).map_err(|_| INVALID)?);
        }
        let state: State = serde_json::from_value(value).map_err(|_| INVALID)?;
        if !matches!(state.flags, 0 | 4)
            || !key_ok(&state.document)
            || state.digest != self.body_digest()
        {
            return Err(INVALID.into());
        }
        let mut end = 0;
        let mut seen = HashSet::new();
        let mut targets = vec![];
        for u in state.units.iter() {
            let data = &u.record;
            if u.s[0] < end
                || ink(&self.source, [end, u.s[0]])
                || !ink(&self.source, u.s)
                || !id_ok(&data.id)
                || !seen.insert(&data.id)
                || matches!(data.origin, Machine | Hand | Imported | Memory) != u.t.is_some()
                || (u.t.is_none()
                    && (data.confirmed.is_some()
                        || u.stale()
                        || data.draft.is_some()
                        || !data.refs.is_empty()))
                || data.origin == Machine && data.draft.is_some()
            {
                return Err(INVALID.into());
            }
            end = u.s[1];
            if let Some(t) = u.t {
                targets.push(t)
            }
        }
        if ink(&self.source, [end, self.source.len_chars()]) {
            return Err(INVALID.into());
        }
        targets.extend(state.orphans.iter().copied());
        targets.sort();
        if targets.iter().any(|&t| !ink(&self.target, t))
            || targets.windows(2).any(|w| overlap(w[0], w[1]))
        {
            return Err(INVALID.into());
        }
        self.id = Arc::from(state.document);
        self.inferred = state.flags == 4;
        self.units = state.units;
        self.orphans = state.orphans;
        self.invalidate_caches();
        Ok(())
    }
}

// The v8 container's original run format. Only an intact, uncontested
// correspondence upgrades to a unit. Mixed ranges require a person.
#[derive(Deserialize)]
#[serde(untagged)]
enum Quote {
    Text(String),
    At(Span),
    None,
}
impl Quote {
    fn read(self, body: &Rope) -> Result<Option<String>> {
        match self {
            Self::Text(s) => Ok(Some(s)),
            Self::None => Ok(None),
            Self::At([a, n]) if a <= body.len_chars() && n <= body.len_chars() - a => {
                Ok(Some(text(body, [a, a + n])))
            }
            _ => Err(INVALID.into()),
        }
    }
}
#[derive(Deserialize)]
#[serde(untagged)]
enum Owner {
    Unit(usize),
    Part(usize, Quote, Quote, Quote),
}
#[derive(Deserialize)]
struct LegacyUnit(
    Quote,
    Quote,
    Quote,
    u8,
    usize,
    usize,
    Vec<(String, String, String)>,
);
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Legacy {
    version: u8,
    flags: u8,
    source: Vec<usize>,
    target: Vec<usize>,
    attrs: Vec<Vec<usize>>,
    owners: Vec<Owner>,
    units: Vec<LegacyUnit>,
    removed_source: Vec<(String, Vec<usize>)>,
    removed_target: Vec<(String, Vec<usize>)>,
}

#[derive(Default, Clone, Copy)]
struct Location {
    at: Option<Span>,
    typed: bool,
    mixed: bool,
}
fn positions(
    body: &Rope,
    runs: &[usize],
    attrs: &[Vec<usize>],
    count: usize,
) -> Result<Vec<Location>> {
    let mut out = vec![Location::default(); count];
    let mut start = 0;
    let mut remaining = body.len_chars().saturating_add(count);
    if runs.len() % 2 != 0 {
        return Err(INVALID.into());
    }
    for item in runs.chunks_exact(2) {
        let n = item[0];
        let attr = attrs.get(item[1]).ok_or(INVALID)?;
        if n == 0 || n > body.len_chars() - start {
            return Err(INVALID.into());
        }
        if let Some([a, b]) = core(body, [start, start + n]) {
            remaining = remaining.checked_sub(attr.len() - 1).ok_or(INVALID)?;
            for &k in &attr[1..] {
                let found = &mut out[k];
                found.typed |= attr[0] & 1 == 0;
                found.mixed |= attr[0] & 2 != 0 || attr.len() != 2;
                let from = if let Some([x, y]) = found.at {
                    found.mixed |= ink(body, [y, a]);
                    x
                } else {
                    a
                };
                found.at = Some([from, b]);
            }
        }
        start += n;
    }
    if start != body.len_chars() {
        return Err(INVALID.into());
    }
    Ok(out)
}
impl Document {
    fn legacy(&mut self, old: Legacy) -> Result<()> {
        let count = old.owners.len();
        if !matches!(old.version, 1 | 2)
            || old.flags > 7
            || old
                .attrs
                .iter()
                .any(|a| a.is_empty() || a[0] > 3 || a[1..].iter().any(|&k| k >= count))
        {
            return Err(INVALID.into());
        }
        let from = positions(&self.source, &old.source, &old.attrs, count)?;
        let to = positions(&self.target, &old.target, &old.attrs, count)?;
        for (raw, runs) in old.removed_source.into_iter().chain(old.removed_target) {
            positions(&Rope::from_str(&raw), &runs, &old.attrs, count)?;
        }
        let mut kept = vec![];
        for LegacyUnit(s, t, b, human, _m, _n, refs) in old.units {
            if human > 1 {
                return Err(INVALID.into());
            }
            let refs = refs
                .into_iter()
                .map(|(kind, source, target)| Reference {
                    kind,
                    source,
                    target,
                })
                .collect::<Vec<_>>();
            kept.push((
                s.read(&self.source)?,
                t.read(&self.target)?,
                b.read(&self.target)?,
                human != 0,
                refs,
            ));
        }
        let mut links = vec![];
        let mut orphans = vec![];
        for (i, owner) in old.owners.into_iter().enumerate() {
            let k = match &owner {
                Owner::Unit(k) | Owner::Part(k, ..) => *k,
            };
            let (source, target, base, human, refs) = kept.get(k).ok_or(INVALID)?;
            let (said, written, draft) = match owner {
                Owner::Unit(_) => (source.clone(), target.clone(), base.clone()),
                Owner::Part(_, s, t, b) => (
                    s.read(&self.source)?,
                    t.read(&self.target)?,
                    b.read(&self.target)?,
                ),
            };
            // Old positional matches stored no proof of authorship. Keep
            // recorded human edits and model baselines in the same file.
            if old.flags != 0 && !*human && draft.is_none() {
                continue;
            }
            let (a, b) = (from[i], to[i]);
            let Some(s) = a.at else {
                if let Some(t) = b.at.filter(|_| !b.mixed) {
                    orphans.push(t)
                }
                continue;
            };
            if a.mixed || b.mixed {
                links.push(self.session.unit(s, None, Doubt));
                continue;
            }
            let Some(t) = b.at else { continue };
            let live = text(&self.target, t);
            let edited = *human
                || b.typed
                || written
                    .as_ref()
                    .or(draft.as_ref())
                    .is_some_and(|v| !words(v, &live));
            let model = old.version == 2 && draft.as_deref().is_some_and(|v| words(v, &live));
            let mut u = self.session.unit(
                s,
                Some(t),
                if edited {
                    Hand
                } else if model {
                    Machine
                } else {
                    Imported
                },
            );
            let r = Arc::make_mut(&mut u.record);
            if !said
                .as_deref()
                .is_some_and(|v| words(v, &text(&self.source, s)))
            {
                r.before = Some(String::new())
            }
            if edited {
                r.draft = draft.filter(|v| !words(v, &live)).map(Into::into)
            }
            if r.before.is_none() {
                r.refs = refs.clone()
            }
            links.push(u);
        }
        links.sort_by_key(|u| u.s);
        // Conflicting old masks cannot establish an owner. Never let
        // malformed shared attributes overlap a trusted target.
        let mut disjoint: Vec<Unit> = vec![];
        for unit in links {
            if let Some(last) = disjoint.last_mut().filter(|u| overlap(u.s, unit.s)) {
                last.s[1] = last.s[1].max(unit.s[1]);
                last.reset(Doubt);
            } else {
                disjoint.push(unit)
            }
        }
        self.units = Arc::new(disjoint);
        self.orphans = Arc::new(orphans);
        self.inferred = old.flags != 0;
        self.invalidate_caches();
        self.fill();
        Ok(())
    }
}

//! Let serde_json decode escapes and numbers. Inspect keys before a map can
//! discard duplicates, including keys that differ only in their JSON spelling.
use serde::de::{DeserializeSeed, Error, MapAccess, SeqAccess, Visitor};
use serde_json::{Map, Value};
use std::fmt;

use super::{INVALID, MAX_ENTRIES, TmResult};

#[derive(Clone, Copy)]
struct Strict(u8);

impl<'de> DeserializeSeed<'de> for Strict {
    type Value = Value;

    fn deserialize<D: serde::Deserializer<'de>>(self, de: D) -> Result<Value, D::Error> {
        if self.0 > 8 {
            return Err(D::Error::custom(INVALID));
        }
        de.deserialize_any(self)
    }
}

impl<'de> Visitor<'de> for Strict {
    type Value = Value;

    fn expecting(&self, f: &mut fmt::Formatter) -> fmt::Result {
        f.write_str("a JSON value")
    }

    fn visit_map<A: MapAccess<'de>>(self, mut input: A) -> Result<Value, A::Error> {
        let mut map = Map::new();
        while let Some(key) = input.next_key::<String>()? {
            if matches!(key.as_str(), "__proto__" | "constructor" | "prototype") {
                return Err(A::Error::custom("tm_forbidden_key"));
            }
            if key.contains('\0') {
                return Err(A::Error::custom("tm_nul"));
            }
            if map.contains_key(&key) {
                return Err(A::Error::custom("tm_duplicate_key"));
            }
            // The widest v1 record is an entry. Bound malformed objects too.
            if map.len() >= 12 {
                return Err(A::Error::custom(INVALID));
            }
            map.insert(key, input.next_value_seed(Strict(self.0 + 1))?);
        }
        Ok(Value::Object(map))
    }

    fn visit_seq<A: SeqAccess<'de>>(self, mut input: A) -> Result<Value, A::Error> {
        let mut items = Vec::new();
        while let Some(item) = input.next_element_seed(Strict(self.0 + 1))? {
            if items.len() == MAX_ENTRIES {
                return Err(A::Error::custom("tm_too_many_entries"));
            }
            // All v1 lists contain records. Serde structs can otherwise
            // deserialize from positional arrays, bypassing the named schema.
            if !item.is_object() {
                return Err(A::Error::custom(INVALID));
            }
            items.push(item);
        }
        Ok(Value::Array(items))
    }

    fn visit_str<E: Error>(self, s: &str) -> Result<Value, E> {
        if s.contains('\0') {
            return Err(E::custom("tm_nul"));
        }
        Ok(Value::from(s))
    }

    fn visit_bool<E>(self, b: bool) -> Result<Value, E> {
        Ok(b.into())
    }
    fn visit_unit<E>(self) -> Result<Value, E> {
        Ok(Value::Null)
    }
    fn visit_i64<E>(self, n: i64) -> Result<Value, E> {
        Ok(n.into())
    }
    fn visit_u64<E>(self, n: u64) -> Result<Value, E> {
        Ok(n.into())
    }
    fn visit_f64<E>(self, n: f64) -> Result<Value, E> {
        Ok(n.into())
    }
}

// serde_json exposes syntax errors by line and byte column. Never return
// library diagnostics to callers, since they can contain private source text.
fn code(input: &str, err: serde_json::Error) -> &'static str {
    let message = err.to_string();
    for code in [
        INVALID,
        "tm_duplicate_key",
        "tm_forbidden_key",
        "tm_nul",
        "tm_too_many_entries",
    ] {
        if message.starts_with(code) {
            return code;
        }
    }
    if message.contains("surrogate") || message.starts_with("unexpected end of hex escape") {
        return "tm_surrogate";
    }
    let line = input
        .split('\n')
        .nth(err.line().saturating_sub(1))
        .unwrap_or("");
    let token = line.get(err.column().saturating_sub(1)..).unwrap_or("");
    if message.starts_with("number out of range")
        || token.starts_with("NaN")
        || token.starts_with("Infinity")
        || token.starts_with("-Infinity")
    {
        return "tm_non_finite";
    }
    "tm_not_json"
}

pub(super) fn decode<T: serde::de::DeserializeOwned>(input: &str) -> TmResult<T> {
    if input.contains('\0') {
        return Err("tm_nul");
    }
    let mut parser = serde_json::Deserializer::from_str(input);
    let value = Strict(0)
        .deserialize(&mut parser)
        .map_err(|e| code(input, e))?;
    parser.end().map_err(|_| "tm_not_json")?;
    if !value.is_object() {
        return Err(INVALID);
    }
    serde_json::from_value(value).map_err(|e| {
        if e.to_string().starts_with("tm_unconfirmed_origin") {
            "tm_unconfirmed_origin"
        } else {
            INVALID
        }
    })
}

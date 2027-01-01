//! Deterministic SHA-256 helpers backed by the `sha2` crate.
//!
//! Used to compute deterministic `raw_sha256` and `source_slots_sha256` digests
//! for `.wuwaterm` v6 format envelopes across PyO3 and WASM.

use sha2::{Digest, Sha256 as InnerSha256};

pub struct Sha256(InnerSha256);

impl Sha256 {
    pub fn new() -> Self {
        Self(InnerSha256::new())
    }

    pub fn update(&mut self, data: &[u8]) {
        self.0.update(data);
    }

    pub fn finalize_hex(self) -> String {
        format!("{:x}", self.0.finalize())
    }
}

pub fn sha256_hex(data: &[u8]) -> String {
    let mut hasher = Sha256::new();
    hasher.update(data);
    hasher.finalize_hex()
}

/// Deterministic digest of source slots separated by NUL (`\u{0000}`), which is
/// guaranteed absent from all valid translatable slots.
pub fn sha256_slots_hex(slots: &[String]) -> String {
    let mut hasher = Sha256::new();
    for (idx, slot) in slots.iter().enumerate() {
        if idx > 0 {
            hasher.update(b"\0");
        }
        hasher.update(slot.as_bytes());
    }
    hasher.finalize_hex()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn nist_fips_180_4_vectors() {
        assert_eq!(
            sha256_hex(b""),
            "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
        );
        assert_eq!(
            sha256_hex(b"abc"),
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        );
        assert_eq!(
            sha256_hex(b"abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq"),
            "248d6a61d20638b8e5c026930c3e6039a33ce45964ff2167f6ecedd419db06c1"
        );
    }

    #[test]
    fn incremental_update_matches_single_shot() {
        let slots = vec!["今汐".to_string(), "Jinhsi".to_string()];
        assert_eq!(sha256_slots_hex(&slots), sha256_hex("今汐\0Jinhsi".as_bytes()));
    }
}

use unicode_general_category::{GeneralCategory::*, get_general_category};
use unicode_normalization::UnicodeNormalization;

pub(crate) fn source_key(s: &str) -> String {
    s.split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
        .to_lowercase()
}

// Compatibility folds are for lookup only. They would erase numeric
// distinctions (① vs 1, Ⅲ vs III) in observed translation variants.
pub(super) fn collision_key(s: &str) -> String {
    source_key(&s.nfkc().collect::<String>())
}

pub(super) fn target_key(s: &str) -> String {
    let stripped = s.replace(
        |c| {
            matches!(
                get_general_category(c),
                ConnectorPunctuation
                    | DashPunctuation
                    | OpenPunctuation
                    | ClosePunctuation
                    | InitialPunctuation
                    | FinalPunctuation
                    | OtherPunctuation
                    | MathSymbol
                    | CurrencySymbol
                    | ModifierSymbol
                    | OtherSymbol
            )
        },
        " ",
    );
    if stripped.trim().is_empty() {
        source_key(s)
    } else {
        source_key(&stripped)
    }
}

fn word(c: char) -> bool {
    c.is_ascii_alphanumeric()
        || matches!(c, '-'|'\''|'’'|'_'|'À'..='Ö'|'Ø'..='ö'|'ø'..='ɏ'|'Ḁ'..='ỿ')
}

pub(super) fn boundary(text: &str, start: usize, end: usize) -> bool {
    let hit = &text[start..end];
    !(hit.starts_with(word) && text[..start].ends_with(word)
        || hit.ends_with(word) && text[end..].starts_with(word))
}

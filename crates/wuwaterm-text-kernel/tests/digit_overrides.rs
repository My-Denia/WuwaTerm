//! Runtime `str.isdigit()` overrides over the frozen Python 3.12 table.
//!
//! Kept as an integration test so the process-wide table is installed in a
//! binary of its own and cannot leak into the unit tests.

use wuwaterm_text_kernel::text_spans::{is_py_isdigit, py_digit_ranges, set_py_digit_overrides};

#[test]
fn runtime_overrides_replace_the_frozen_digit_table() {
    // Frozen Python 3.12 (Unicode 15.0.0) baseline.
    assert!(py_digit_ranges().contains(&(0x11F50, 0x11F59)));
    assert!(is_py_isdigit('\u{11F50}'));
    assert!(is_py_isdigit('²'));
    assert!(is_py_isdigit('7'));
    assert!(!is_py_isdigit('½'));

    // Python 3.11's Unicode 14.0.0 delta: Kawi/Nag Mundari were added in 15.0.
    assert!(set_py_digit_overrides(
        vec![(0x1E4F0, 0x1E4F9)],
        vec![(0x11F50, 0x11F59)],
    ));

    assert!(!is_py_isdigit('\u{11F50}'));
    assert!(is_py_isdigit('\u{1E4F0}'));
    // Everything outside the delta keeps the frozen table.
    assert!(is_py_isdigit('7'));
    assert!(is_py_isdigit('²'));
    assert!(!is_py_isdigit('½'));

    // One runtime per process: a second install is refused.
    assert!(!set_py_digit_overrides(Vec::new(), Vec::new()));
}

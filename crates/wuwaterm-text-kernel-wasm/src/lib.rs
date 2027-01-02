//! WebAssembly (`wasm32-unknown-unknown`) linear-memory ABI for WuwaTerm's
//! shared text kernel.
//!
//! Designed for zero-bundler consumption in Browser, Web Worker, and Node.js
//! runtimes via `js/index.mjs`. Every function accepts UTF-8 JSON input in
//! linear memory and writes its UTF-8 JSON output (or error message) to a
//! module-owned result buffer readable via `wasm_result_ptr` / `wasm_result_len`.

use std::alloc::{Layout, alloc_zeroed, dealloc};
use std::cell::{Cell, RefCell};
use std::collections::HashMap;

use serde::{Deserialize, Serialize};
use serde_json::Value;
use wuwaterm_text_kernel::aho_corasick::{AhoCorasick, RawMatch, TermPattern};
use wuwaterm_text_kernel::consistency_lqa::LqaSession;
use wuwaterm_text_kernel::formats::{
    FormatsDocument, formats_export_proofsheet_v1_json, formats_export_v1_json,
    formats_parse_v1_json, formats_srt_qa_v1_json, formats_validate_slots_v1_json,
    rfc4180_format_rows_v1_json, rfc4180_parse_rows_v1_json,
};
use wuwaterm_text_kernel::manuscript::{ManuscriptSession, Side};
use wuwaterm_text_kernel::segmentation::{
    AlignmentItem, AlignmentSpan, SEGMENT_LIMIT, SegmentPair, pair_segments,
    pair_segments_with_gaps, segment_text,
};
use wuwaterm_text_kernel::structure_check::{
    STRUCTURE_CHECK_VERSION, STRUCTURE_CHECKS, StructureSpan, check_segments_batch,
};
use wuwaterm_text_kernel::text_spans::{
    build_scalar_to_utf16_map, build_utf16_to_scalar_map, paragraph_ranges,
    review_sentence_ranges_v2, scalar_len, scalar_to_utf16, segment_core, sentence_ranges,
    sentence_ranges_v2, utf16_len, utf16_to_scalar,
};
use wuwaterm_text_kernel::{KERNEL_CAPABILITIES, KERNEL_VERSION, STRUCTURED_FORMATS_VERSION};

/// Size and alignment of the module-owned reusable input buffer (64 KiB).
/// Payloads up to 64 KiB skip `wasm_alloc` / `LIVE_ALLOCS` / `wasm_dealloc`.
const INPUT_SCRATCH_CAP: usize = 65536;
const INPUT_SCRATCH_ALIGN: usize = 4;

struct ScratchBuf(*mut u8);

impl ScratchBuf {
    fn new() -> Self {
        let layout = Layout::from_size_align(INPUT_SCRATCH_CAP, INPUT_SCRATCH_ALIGN)
            .expect("valid input scratch layout");
        let ptr = unsafe { alloc_zeroed(layout) };
        Self(ptr)
    }
}

impl Drop for ScratchBuf {
    fn drop(&mut self) {
        if !self.0.is_null() {
            let layout = Layout::from_size_align(INPUT_SCRATCH_CAP, INPUT_SCRATCH_ALIGN)
                .expect("valid input scratch layout");
            unsafe { dealloc(self.0, layout) };
        }
    }
}

thread_local! {
    static RESULT_BUF: RefCell<Vec<u8>> = const { RefCell::new(Vec::new()) };
    static INPUT_SCRATCH: RefCell<Option<ScratchBuf>> = const { RefCell::new(None) };
    static INPUT_SCRATCH_ADDR: Cell<usize> = const { Cell::new(0) };
    static AUTOMATONS: HandleTable<AhoCorasick> = HandleTable::new(MAX_AUTOMATON_SLOTS);
    static MANUSCRIPT_SESSIONS: HandleTable<ManuscriptSession> = HandleTable::new(MAX_DOCUMENT_SLOTS);
    static LQA_SESSIONS: HandleTable<LqaSession> = HandleTable::new(MAX_DOCUMENT_SLOTS);
    static FORMAT_DOCUMENTS: HandleTable<FormatsDocument> =
        HandleTable::new(MAX_DOCUMENT_SLOTS);
    // Tracks every live guest allocation: base ptr address -> requested byte length.
    // The actual allocator layout size is always `requested_len.max(1)` with alignment 4.
    static LIVE_ALLOCS: RefCell<HashMap<usize, usize>> = RefCell::new(HashMap::new());
}

/// Slots per handle table. A handle that is never freed caps the table, so a
/// forgotten `free` fails loudly instead of growing WASM memory without bound.
/// Automata keep a generous cap (they shipped uncapped); review sessions and
/// format documents hold whole documents, so their cap stays tight.
const MAX_AUTOMATON_SLOTS: usize = 64;
const MAX_DOCUMENT_SLOTS: usize = 16;

#[unsafe(no_mangle)]
pub unsafe extern "C" fn wasm_manuscript_session_open(ptr: *const u8, len: usize) -> u32 {
    insert_session(unsafe { read_utf8_slice(ptr, len) }.and_then(ManuscriptSession::open_json))
}

#[unsafe(no_mangle)]
pub extern "C" fn wasm_manuscript_session_fork(handle: u32) -> u32 {
    insert_session(
        MANUSCRIPT_SESSIONS
            .with(|t| t.with(handle, ManuscriptSession::fork))
            .map_err(|e| e.message("manuscript session")),
    )
}

fn insert_session(result: Result<ManuscriptSession, String>) -> u32 {
    let result = result.and_then(|session| {
        MANUSCRIPT_SESSIONS
            .with(|t| t.insert(session))
            .map_err(|e| e.message("manuscript session"))
    });
    match result {
        Ok(handle) => {
            set_result_bytes(vec![]);
            handle
        }
        Err(message) => {
            set_error(message);
            0
        }
    }
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn wasm_manuscript_session_call(
    handle: u32,
    ptr: *const u8,
    len: usize,
) -> u32 {
    let input = match unsafe { read_utf8_slice(ptr, len) } {
        Ok(input) => input,
        Err(e) => return set_error(e),
    };
    match MANUSCRIPT_SESSIONS.with(|t| t.with_mut(handle, |s| s.request_json(input))) {
        Ok(Ok(output)) => {
            set_result_bytes(output.into_bytes());
            0
        }
        Ok(Err(e)) => set_error(e),
        Err(e) => set_error(e.message("manuscript session")),
    }
}

#[unsafe(no_mangle)]
pub extern "C" fn wasm_manuscript_session_free(handle: u32) -> u32 {
    match MANUSCRIPT_SESSIONS.with(|t| t.remove(handle)) {
        Ok(()) => {
            set_result_bytes(vec![]);
            0
        }
        Err(e) => set_error(e.message("manuscript session")),
    }
}

fn parse_side_u32(side: u32) -> Result<Side, String> {
    match side {
        0 => Ok(Side::Source),
        1 => Ok(Side::Target),
        _ => Err(format!("invalid manuscript side {side}")),
    }
}

const EDIT_FLAG_COALESCE: u32 = 1 << 0;
const EDIT_FLAG_PASTED: u32 = 1 << 1;
const EDIT_FLAG_INFERRED: u32 = 1 << 2;
const EDIT_FLAGS_MASK: u32 = EDIT_FLAG_COALESCE | EDIT_FLAG_PASTED | EDIT_FLAG_INFERRED;

/// Convert a UTF-16 code-unit offset to a Unicode scalar offset on one side of
/// a manuscript session. Returns `u32::MAX` (with error in `RESULT_BUF`) on
/// invalid handle/side, out-of-bounds offset, or mid-surrogate split.
#[unsafe(no_mangle)]
pub extern "C" fn wasm_ms_utf16_to_scalar(handle: u32, side: u32, utf16: u32) -> u32 {
    let side = match parse_side_u32(side) {
        Ok(s) => s,
        Err(e) => {
            set_error(e);
            return u32::MAX;
        }
    };
    match MANUSCRIPT_SESSIONS.with(|t| t.with(handle, |s| s.utf16_to_scalar(side, utf16 as usize))) {
        Ok(Ok(scalar)) => match u32::try_from(scalar) {
            Ok(v) if v != u32::MAX => v,
            _ => {
                set_error("scalar offset overflow");
                u32::MAX
            }
        },
        Ok(Err(e)) => {
            set_error(e);
            u32::MAX
        }
        Err(e) => {
            set_error(e.message("manuscript session"));
            u32::MAX
        }
    }
}

/// Convert a Unicode scalar offset to a UTF-16 code-unit offset on one side of
/// a manuscript session. Returns `u32::MAX` on invalid handle/side or OOB.
#[unsafe(no_mangle)]
pub extern "C" fn wasm_ms_scalar_to_utf16(handle: u32, side: u32, scalar: u32) -> u32 {
    let side = match parse_side_u32(side) {
        Ok(s) => s,
        Err(e) => {
            set_error(e);
            return u32::MAX;
        }
    };
    match MANUSCRIPT_SESSIONS.with(|t| t.with(handle, |s| s.scalar_to_utf16(side, scalar as usize)))
    {
        Ok(Ok(u16_off)) => match u32::try_from(u16_off) {
            Ok(v) if v != u32::MAX => v,
            _ => {
                set_error("utf16 offset overflow");
                u32::MAX
            }
        },
        Ok(Err(e)) => {
            set_error(e);
            u32::MAX
        }
        Err(e) => {
            set_error(e.message("manuscript session"));
            u32::MAX
        }
    }
}

/// Batch in-place coordinate mapping over `count` little-endian `u32` values at
/// `ptr`. `dir == 0` maps scalar -> UTF-16; `dir == 1` maps UTF-16 -> scalar
/// (failing closed on mid-surrogate offsets). Returns `0` on success, `1` on
/// error (message in `RESULT_BUF`).
#[unsafe(no_mangle)]
pub unsafe extern "C" fn wasm_ms_map_coords(
    handle: u32,
    side: u32,
    dir: u32,
    ptr: *mut u8,
    count: usize,
) -> u32 {
    let side = match parse_side_u32(side) {
        Ok(s) => s,
        Err(e) => return set_error(e),
    };
    if dir > 1 {
        return set_error(format!("invalid coordinate mapping direction {dir}"));
    }
    let Some(byte_len) = count.checked_mul(4) else {
        return set_error("coordinate buffer overflow");
    };
    if count > 0 {
        if ptr.is_null() {
            return set_error("null input pointer");
        }
        if !is_within_live_allocation(ptr as usize, byte_len) {
            return set_error("input pointer/length outside live WASM allocation");
        }
    }
    match MANUSCRIPT_SESSIONS.with(|t| {
        t.with(handle, |s| -> Result<(), String> {
            if count == 0 {
                return Ok(());
            }
            let bytes = unsafe { std::slice::from_raw_parts_mut(ptr, byte_len) };
            let chars_len = s.text_len(side);
            let utf16_len = s.text_len_utf16(side);
            if chars_len == utf16_len {
                for chunk in bytes.chunks_exact(4) {
                    let val = u32::from_le_bytes([chunk[0], chunk[1], chunk[2], chunk[3]]) as usize;
                    if val > chars_len {
                        return Err("invalid manuscript range or state".into());
                    }
                }
                return Ok(());
            }
            for chunk in bytes.chunks_exact_mut(4) {
                let val = u32::from_le_bytes([chunk[0], chunk[1], chunk[2], chunk[3]]) as usize;
                let mapped = if dir == 0 {
                    s.scalar_to_utf16(side, val)?
                } else {
                    s.utf16_to_scalar(side, val)?
                };
                let out = u32::try_from(mapped)
                    .ok()
                    .filter(|&v| v != u32::MAX)
                    .ok_or_else(|| "coordinate overflow".to_string())?;
                chunk.copy_from_slice(&out.to_le_bytes());
            }
            Ok(())
        })
    }) {
        Ok(Ok(())) => 0,
        Ok(Err(e)) => set_error(e),
        Err(e) => set_error(e.message("manuscript session")),
    }
}

/// Write raw UTF-8 bytes of `Rope::slice(start_scalar..end_scalar)` directly
/// into `RESULT_BUF`, bypassing JSON escaping and `JSON.parse`.
/// Pass `end_scalar == u32::MAX` to read through the end of the side.
#[unsafe(no_mangle)]
pub extern "C" fn wasm_ms_read_slice(
    handle: u32,
    side: u32,
    start_scalar: u32,
    end_scalar: u32,
) -> u32 {
    let side = match parse_side_u32(side) {
        Ok(s) => s,
        Err(e) => return set_error(e),
    };
    match MANUSCRIPT_SESSIONS.with(|t| {
        t.with(handle, |s| {
            let end = if end_scalar == u32::MAX {
                s.text_len(side)
            } else {
                end_scalar as usize
            };
            RESULT_BUF.with(|buf| {
                s.write_slice_utf8(side, start_scalar as usize, end, &mut buf.borrow_mut())
            })
        })
    }) {
        Ok(Ok(())) => 0,
        Ok(Err(e)) => set_error(e),
        Err(e) => set_error(e.message("manuscript session")),
    }
}

/// Single-range UTF-16 hot-path edit with zero JSON input parsing.
/// `flags`: bit 0 = `coalesce`, bit 1 = `pasted`, bit 2 = `inferred`.
/// Writes the resulting `Step` JSON to `RESULT_BUF` and returns `0`, or `1`
/// with an error message in `RESULT_BUF`.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn wasm_ms_edit_utf16(
    handle: u32,
    side: u32,
    from_u16: u32,
    to_u16: u32,
    flags: u32,
    ptr: *const u8,
    len: usize,
) -> u32 {
    let side = match parse_side_u32(side) {
        Ok(s) => s,
        Err(e) => return set_error(e),
    };
    if flags & !EDIT_FLAGS_MASK != 0 {
        return set_error(format!("invalid edit flags {flags}"));
    }
    let text = if len == 0 && ptr.is_null() {
        ""
    } else {
        match unsafe { read_utf8_slice(ptr, len) } {
            Ok(s) => s,
            Err(e) => return set_error(e),
        }
    };
    let coalesce = (flags & EDIT_FLAG_COALESCE) != 0;
    let pasted = (flags & EDIT_FLAG_PASTED) != 0;
    let inferred = (flags & EDIT_FLAG_INFERRED) != 0;
    match MANUSCRIPT_SESSIONS.with(|t| {
        t.with_mut(handle, |s| {
            s.edit_utf16_with_flags(
                side,
                from_u16 as usize,
                to_u16 as usize,
                text.to_owned(),
                coalesce,
                pasted,
                inferred,
            )
        })
    }) {
        Ok(Ok(step)) => set_ok_json(&step),
        Ok(Err(e)) => set_error(e),
        Err(e) => set_error(e.message("manuscript session")),
    }
}

/// Return the session's monotonic persisted state revision as an exact
/// IEEE-754 integer (`0..=2^53 - 1`), or `-1.0` (with error in `RESULT_BUF`)
/// on invalid handle or overflow past JS `Number.MAX_SAFE_INTEGER`.
#[unsafe(no_mangle)]
pub extern "C" fn wasm_ms_state_rev(handle: u32) -> f64 {
    const MAX_SAFE_INT: u64 = (1u64 << 53) - 1;
    match MANUSCRIPT_SESSIONS.with(|t| t.with(handle, ManuscriptSession::state_rev)) {
        Ok(rev) if rev <= MAX_SAFE_INT => rev as f64,
        Ok(_) => {
            set_error("state_rev exceeds JS safe integer range");
            -1.0
        }
        Err(e) => {
            set_error(e.message("manuscript session"));
            -1.0
        }
    }
}

/// Mark the session's current persisted state revision as saved and break
/// typing coalescing so subsequent edits open a new undo boundary.
/// Returns `0` on success, `1` on invalid handle (message in `RESULT_BUF`).
#[unsafe(no_mangle)]
pub extern "C" fn wasm_ms_mark_saved(handle: u32) -> u32 {
    match MANUSCRIPT_SESSIONS.with(|t| t.with_mut(handle, ManuscriptSession::mark_saved)) {
        Ok(()) => 0,
        Err(e) => set_error(e.message("manuscript session")),
    }
}

/// Clear any saved state revision baseline so `wasm_ms_is_dirty` reports dirty.
/// Returns `0` on success, `1` on invalid handle (message in `RESULT_BUF`).
#[unsafe(no_mangle)]
pub extern "C" fn wasm_ms_clear_saved(handle: u32) -> u32 {
    match MANUSCRIPT_SESSIONS.with(|t| t.with_mut(handle, ManuscriptSession::clear_saved)) {
        Ok(()) => 0,
        Err(e) => set_error(e.message("manuscript session")),
    }
}

/// O(1) dirty check against the last `wasm_ms_mark_saved` revision.
/// Returns `0` (clean), `1` (dirty), or `u32::MAX` on invalid handle
/// (message in `RESULT_BUF`).
#[unsafe(no_mangle)]
pub extern "C" fn wasm_ms_is_dirty(handle: u32) -> u32 {
    match MANUSCRIPT_SESSIONS.with(|t| t.with(handle, ManuscriptSession::is_dirty)) {
        Ok(dirty) => u32::from(dirty),
        Err(e) => {
            set_error(e.message("manuscript session"));
            u32::MAX
        }
    }
}

enum HandleError {
    Invalid(u32),
    NotFound(u32),
    Full(usize),
}

impl HandleError {
    fn message(&self, label: &str) -> String {
        match self {
            Self::Invalid(handle) => format!("invalid {label} handle {handle}"),
            Self::NotFound(handle) => format!("{label} handle {handle} not found"),
            Self::Full(slots) => format!("{label} handle table is full ({slots} slots)"),
        }
    }
}

/// Low 8 bits of a handle hold the 1-based slot number, the high 24 bits hold
/// that slot's generation. Freeing a slot bumps its generation, so a stale
/// handle can never read, mutate or free the slot's next occupant.
const SLOT_BITS: u32 = 8;
const SLOT_MASK: u32 = (1 << SLOT_BITS) - 1;
const MAX_GENERATION: u32 = (1 << (32 - SLOT_BITS)) - 1;

const _: () = assert!(MAX_AUTOMATON_SLOTS <= SLOT_MASK as usize);
const _: () = assert!(MAX_DOCUMENT_SLOTS <= SLOT_MASK as usize);

fn next_generation(generation: u32) -> u32 {
    // Keep 0 unused so handle 0 always stays invalid.
    if generation >= MAX_GENERATION {
        1
    } else {
        generation + 1
    }
}

fn encode_handle(generation: u32, index: usize) -> u32 {
    (generation << SLOT_BITS) | (index as u32 + 1)
}

struct Slot<T> {
    generation: u32,
    value: Option<T>,
}

/// Generation-checked slot table: free slots are reused, a full table rejects
/// the new value so the caller can drop it, and stale handles fail closed.
struct HandleTable<T> {
    capacity: usize,
    slots: RefCell<Vec<Slot<T>>>,
}

impl<T> HandleTable<T> {
    const fn new(capacity: usize) -> Self {
        Self {
            capacity,
            slots: RefCell::new(Vec::new()),
        }
    }

    fn insert(&self, value: T) -> Result<u32, HandleError> {
        let mut slots = self.slots.borrow_mut();
        for (index, slot) in slots.iter_mut().enumerate() {
            if slot.value.is_none() {
                slot.value = Some(value);
                return Ok(encode_handle(slot.generation, index));
            }
        }
        if slots.len() >= self.capacity {
            return Err(HandleError::Full(self.capacity));
        }
        slots.push(Slot {
            generation: 1,
            value: Some(value),
        });
        Ok(encode_handle(1, slots.len() - 1))
    }

    fn resolve(slots: &[Slot<T>], handle: u32) -> Result<usize, HandleError> {
        let slot_number = handle & SLOT_MASK;
        let generation = handle >> SLOT_BITS;
        if slot_number == 0 || generation == 0 {
            return Err(HandleError::Invalid(handle));
        }
        let index = slot_number as usize - 1;
        match slots.get(index) {
            Some(slot) if slot.generation == generation && slot.value.is_some() => Ok(index),
            _ => Err(HandleError::NotFound(handle)),
        }
    }

    fn with<R>(&self, handle: u32, run: impl FnOnce(&T) -> R) -> Result<R, HandleError> {
        let slots = self.slots.borrow();
        let index = Self::resolve(&slots, handle)?;
        match slots[index].value.as_ref() {
            Some(value) => Ok(run(value)),
            None => Err(HandleError::NotFound(handle)),
        }
    }

    fn with_mut<R>(&self, handle: u32, run: impl FnOnce(&mut T) -> R) -> Result<R, HandleError> {
        let mut slots = self.slots.borrow_mut();
        let index = Self::resolve(&slots, handle)?;
        match slots[index].value.as_mut() {
            Some(value) => Ok(run(value)),
            None => Err(HandleError::NotFound(handle)),
        }
    }

    fn remove(&self, handle: u32) -> Result<(), HandleError> {
        let mut slots = self.slots.borrow_mut();
        let index = Self::resolve(&slots, handle)?;
        let slot = &mut slots[index];
        slot.value = None;
        slot.generation = next_generation(slot.generation);
        Ok(())
    }
}

fn set_result_bytes(bytes: Vec<u8>) {
    RESULT_BUF.with(|buf| {
        *buf.borrow_mut() = bytes;
    });
}

fn set_error(msg: impl Into<String>) -> u32 {
    set_result_bytes(msg.into().into_bytes());
    1
}

fn set_ok_json<T: Serialize>(value: &T) -> u32 {
    match serde_json::to_vec(value) {
        Ok(bytes) => {
            set_result_bytes(bytes);
            0
        }
        Err(err) => set_error(format!("json serialization failed: {err}")),
    }
}

fn is_within_live_allocation(addr: usize, len: usize) -> bool {
    let Some(end) = addr.checked_add(len) else {
        return false;
    };
    let scratch = INPUT_SCRATCH_ADDR.with(Cell::get);
    if scratch != 0 && addr >= scratch && end <= scratch + INPUT_SCRATCH_CAP {
        return true;
    }
    LIVE_ALLOCS.with(|slot| {
        let map = slot.borrow();
        if let Some(&alloc_len) = map.get(&addr) {
            return len <= alloc_len;
        }
        map.iter().any(|(&base, &alloc_len)| {
            base <= addr
                && base
                    .checked_add(alloc_len)
                    .is_some_and(|alloc_end| end <= alloc_end)
        })
    })
}

unsafe fn read_utf8_slice<'a>(ptr: *const u8, len: usize) -> Result<&'a str, String> {
    if ptr.is_null() {
        return Err("null input pointer".to_string());
    }
    if !is_within_live_allocation(ptr as usize, len) {
        return Err("input pointer/length outside live WASM allocation".to_string());
    }
    if len == 0 {
        return Ok("");
    }
    let slice = unsafe { std::slice::from_raw_parts(ptr, len) };
    std::str::from_utf8(slice).map_err(|err| format!("invalid UTF-8 input: {err}"))
}

// ---------------------------------------------------------------------------
// Memory & Result Buffer Exports
// ---------------------------------------------------------------------------

#[unsafe(no_mangle)]
pub extern "C" fn wasm_input_buf_ptr() -> *mut u8 {
    INPUT_SCRATCH.with(|slot| {
        let mut guard = slot.borrow_mut();
        let buf = guard.get_or_insert_with(ScratchBuf::new);
        INPUT_SCRATCH_ADDR.with(|addr| addr.set(buf.0 as usize));
        buf.0
    })
}

#[unsafe(no_mangle)]
pub extern "C" fn wasm_input_buf_cap() -> usize {
    INPUT_SCRATCH_CAP
}

#[unsafe(no_mangle)]
pub extern "C" fn wasm_alloc(len: usize) -> *mut u8 {
    let size = len.max(1);
    let Ok(layout) = Layout::from_size_align(size, 4) else {
        return std::ptr::null_mut();
    };
    let ptr = unsafe { alloc_zeroed(layout) };
    if !ptr.is_null() {
        LIVE_ALLOCS.with(|slot| {
            slot.borrow_mut().insert(ptr as usize, len);
        });
    }
    ptr
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn wasm_dealloc(ptr: *mut u8, _len: usize) {
    if ptr.is_null() {
        return;
    }
    let recorded_len = LIVE_ALLOCS.with(|slot| slot.borrow_mut().remove(&(ptr as usize)));
    let Some(alloc_len) = recorded_len else {
        // Ignore unknown or already-freed pointers instead of corrupting the allocator.
        return;
    };
    let size = alloc_len.max(1);
    if let Ok(layout) = Layout::from_size_align(size, 4) {
        unsafe { dealloc(ptr, layout) };
    }
}

#[unsafe(no_mangle)]
pub extern "C" fn wasm_result_ptr() -> *const u8 {
    RESULT_BUF.with(|buf| buf.borrow().as_ptr())
}

#[unsafe(no_mangle)]
pub extern "C" fn wasm_result_len() -> usize {
    RESULT_BUF.with(|buf| buf.borrow().len())
}

#[unsafe(no_mangle)]
pub extern "C" fn wasm_version() -> u32 {
    #[derive(Serialize)]
    struct VersionResp<'a> {
        version: &'a str,
        segment_limit: usize,
        consistency_lqa_version: &'a str,
        document_anchor_extract_version: &'a str,
        structured_formats_version: &'a str,
        capabilities: &'a [&'a str],
    }
    set_ok_json(&VersionResp {
        version: KERNEL_VERSION,
        segment_limit: SEGMENT_LIMIT,
        consistency_lqa_version: wuwaterm_text_kernel::CONSISTENCY_LQA_VERSION,
        document_anchor_extract_version: wuwaterm_text_kernel::DOCUMENT_ANCHOR_EXTRACT_VERSION,
        structured_formats_version: STRUCTURED_FORMATS_VERSION,
        capabilities: KERNEL_CAPABILITIES,
    })
}

// ---------------------------------------------------------------------------
// Core JSON Handlers (testable on native targets too)
// ---------------------------------------------------------------------------

#[derive(Deserialize)]
struct TextSpansReq {
    text: String,
}

#[derive(Serialize)]
struct TextSpansResp {
    core: (usize, usize),
    paragraphs: Vec<(usize, usize)>,
    sentences: Vec<(usize, usize)>,
    sentences_v2: Vec<(usize, usize)>,
    review_sentences_v2: Vec<(usize, usize)>,
}

pub fn handle_text_spans_json(input: &str) -> Result<String, String> {
    let req: TextSpansReq = serde_json::from_str(input).map_err(|e| e.to_string())?;
    let slen = scalar_len(&req.text);
    let resp = TextSpansResp {
        core: segment_core(&req.text, 0, slen),
        paragraphs: paragraph_ranges(&req.text),
        sentences: sentence_ranges(&req.text),
        sentences_v2: sentence_ranges_v2(&req.text),
        review_sentences_v2: review_sentence_ranges_v2(&req.text),
    };
    serde_json::to_string(&resp).map_err(|e| e.to_string())
}

#[derive(Deserialize)]
struct SegmentTextReq {
    text: String,
    #[serde(default = "default_limit")]
    limit: usize,
    #[serde(default)]
    include_utf16: bool,
}

fn default_limit() -> usize {
    SEGMENT_LIMIT
}

#[derive(Serialize)]
struct SegmentDto {
    start: usize,
    end: usize,
    core_start: usize,
    core_end: usize,
    hard_cut: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    utf16_start: Option<usize>,
    #[serde(skip_serializing_if = "Option::is_none")]
    utf16_end: Option<usize>,
    #[serde(skip_serializing_if = "Option::is_none")]
    utf16_core_start: Option<usize>,
    #[serde(skip_serializing_if = "Option::is_none")]
    utf16_core_end: Option<usize>,
}

pub fn handle_segment_text_json(input: &str) -> Result<String, String> {
    let req: SegmentTextReq = serde_json::from_str(input).map_err(|e| e.to_string())?;
    if req.limit == 0 {
        return Err("limit must be positive".to_string());
    }
    let segs = segment_text(&req.text, req.limit);
    let u16_map = req
        .include_utf16
        .then(|| build_scalar_to_utf16_map(&req.text));
    let out: Vec<SegmentDto> = segs
        .into_iter()
        .map(|s| {
            let (u_s, u_e, u_cs, u_ce) = match &u16_map {
                Some(m) => (
                    Some(m[s.start]),
                    Some(m[s.end]),
                    Some(m[s.core_start]),
                    Some(m[s.core_end]),
                ),
                None => (None, None, None, None),
            };
            SegmentDto {
                start: s.start,
                end: s.end,
                core_start: s.core_start,
                core_end: s.core_end,
                hard_cut: s.hard_cut,
                utf16_start: u_s,
                utf16_end: u_e,
                utf16_core_start: u_cs,
                utf16_core_end: u_ce,
            }
        })
        .collect();
    serde_json::to_string(&out).map_err(|e| e.to_string())
}

fn parse_json_exact_int(val: &Value, name: &str) -> Result<i64, String> {
    if val.is_boolean() || !val.is_number() {
        return Err(format!("{name} offsets must be integers"));
    }
    if let Some(i) = val.as_i64() {
        return Ok(i);
    }
    if let Some(u) = val.as_u64() {
        return i64::try_from(u).map_err(|_| format!("{name} span is out of bounds"));
    }
    Err(format!("{name} offsets must be integers"))
}

fn checked_i64_to_usize(val: i64, out_of_bounds_msg: &str) -> Result<usize, String> {
    usize::try_from(val).map_err(|_| out_of_bounds_msg.to_string())
}

fn parse_json_span(name: &str, val: &Value) -> Result<AlignmentSpan, String> {
    let Some(obj) = val.as_object() else {
        return Err(format!("{name} span is not valid"));
    };
    if obj.len() != 3
        || !obj.contains_key("start")
        || !obj.contains_key("end")
        || !obj.contains_key("text")
    {
        return Err(format!("{name} span is not valid"));
    }
    let start_i = parse_json_exact_int(&obj["start"], name)?;
    let end_i = parse_json_exact_int(&obj["end"], name)?;
    let bounds_err = format!("{name} span is out of bounds");
    let start = checked_i64_to_usize(start_i, &bounds_err)?;
    let end = checked_i64_to_usize(end_i, &bounds_err)?;
    let Some(text) = obj["text"].as_str() else {
        return Err(format!("{name} span text does not match the text"));
    };
    Ok(AlignmentSpan {
        start,
        end,
        text: text.to_string(),
    })
}

fn parse_json_alignments(val: &Value) -> Result<Option<Vec<AlignmentItem>>, String> {
    if val.is_null() {
        return Ok(None);
    }
    let Some(arr) = val.as_array() else {
        return Err("alignments must be an array".to_string());
    };
    let mut items = Vec::with_capacity(arr.len());
    for entry in arr {
        let Some(obj) = entry.as_object() else {
            return Err("alignment keys are not valid".to_string());
        };
        if obj.len() != 2 || !obj.contains_key("source") || !obj.contains_key("target") {
            return Err("alignment keys are not valid".to_string());
        }
        let source = parse_json_span("source", &obj["source"])?;
        let target = if obj["target"].is_null() {
            None
        } else {
            Some(parse_json_span("target", &obj["target"])?)
        };
        items.push(AlignmentItem { source, target });
    }
    Ok(Some(items))
}

#[derive(Serialize)]
struct RegionDto {
    start: usize,
    end: usize,
    core_start: usize,
    core_end: usize,
    #[serde(skip_serializing_if = "Option::is_none")]
    utf16_start: Option<usize>,
    #[serde(skip_serializing_if = "Option::is_none")]
    utf16_end: Option<usize>,
    #[serde(skip_serializing_if = "Option::is_none")]
    utf16_core_start: Option<usize>,
    #[serde(skip_serializing_if = "Option::is_none")]
    utf16_core_end: Option<usize>,
}

#[derive(Serialize)]
struct SegmentPairDto {
    index: usize,
    status: &'static str,
    hard_cut: bool,
    source: RegionDto,
    target: RegionDto,
}

#[derive(Serialize)]
struct PairSegmentsWithGapsResp {
    pairs: Vec<SegmentPairDto>,
    version: &'static str,
}

struct ParsedPairRequest<'a> {
    source: &'a str,
    target: &'a str,
    limit: usize,
    include_utf16: bool,
    alignments: Option<Vec<AlignmentItem>>,
}

fn parse_pair_request<'a>(val: &'a Value) -> Result<ParsedPairRequest<'a>, String> {
    let Some(obj) = val.as_object() else {
        return Err("request must be a JSON object".to_string());
    };
    let source = obj
        .get("source")
        .and_then(Value::as_str)
        .ok_or_else(|| "missing string field 'source'".to_string())?;
    let target = obj
        .get("target")
        .and_then(Value::as_str)
        .ok_or_else(|| "missing string field 'target'".to_string())?;
    let limit = match obj.get("limit") {
        None | Some(Value::Null) => SEGMENT_LIMIT,
        Some(v) => {
            let i = parse_json_exact_int(v, "limit")?;
            if i <= 0 {
                return Err("limit must be positive".to_string());
            }
            checked_i64_to_usize(i, "limit is out of bounds")?
        }
    };
    let include_utf16 = obj
        .get("include_utf16")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let alignments = match obj.get("alignments") {
        None => None,
        Some(v) => parse_json_alignments(v)?,
    };
    Ok(ParsedPairRequest {
        source,
        target,
        limit,
        include_utf16,
        alignments,
    })
}

fn format_pair_dtos(
    pairs: Vec<SegmentPair>,
    source: &str,
    target: &str,
    include_utf16: bool,
) -> Vec<SegmentPairDto> {
    let src_u16 = include_utf16.then(|| build_scalar_to_utf16_map(source));
    let tgt_u16 = include_utf16.then(|| build_scalar_to_utf16_map(target));
    pairs
        .into_iter()
        .map(|p| {
            let map_reg = |r: wuwaterm_text_kernel::segmentation::Region,
                           m: &Option<Vec<usize>>| RegionDto {
                start: r.start,
                end: r.end,
                core_start: r.core_start,
                core_end: r.core_end,
                utf16_start: m.as_ref().map(|v| v[r.start]),
                utf16_end: m.as_ref().map(|v| v[r.end]),
                utf16_core_start: m.as_ref().map(|v| v[r.core_start]),
                utf16_core_end: m.as_ref().map(|v| v[r.core_end]),
            };
            SegmentPairDto {
                index: p.index,
                status: p.status.as_str(),
                hard_cut: p.hard_cut,
                source: map_reg(p.source, &src_u16),
                target: map_reg(p.target, &tgt_u16),
            }
        })
        .collect()
}

pub fn handle_pair_segments_json(input: &str) -> Result<String, String> {
    let val: Value = serde_json::from_str(input).map_err(|e| e.to_string())?;
    let req = parse_pair_request(&val)?;
    let pairs = pair_segments(req.source, req.target, req.limit, req.alignments.as_deref())
        .map_err(|err| err.0)?;
    let out = format_pair_dtos(pairs, req.source, req.target, req.include_utf16);
    serde_json::to_string(&out).map_err(|e| e.to_string())
}

pub fn handle_pair_segments_with_gaps_json(input: &str) -> Result<String, String> {
    let val: Value = serde_json::from_str(input).map_err(|e| e.to_string())?;
    let req = parse_pair_request(&val)?;
    let (pairs, version) =
        pair_segments_with_gaps(req.source, req.target, req.limit, req.alignments.as_deref())
            .map_err(|err| err.0)?;
    let out = PairSegmentsWithGapsResp {
        pairs: format_pair_dtos(pairs, req.source, req.target, req.include_utf16),
        version,
    };
    serde_json::to_string(&out).map_err(|e| e.to_string())
}

#[derive(Deserialize)]
#[serde(untagged)]
enum PatternSpec {
    Surface(String),
    WithOrder { surface: String, order: usize },
}

fn build_automaton_from_specs(specs: Vec<PatternSpec>) -> AhoCorasick {
    let patterns: Vec<TermPattern> = specs
        .into_iter()
        .enumerate()
        .map(|(idx, spec)| match spec {
            PatternSpec::Surface(s) => TermPattern::new(s, idx),
            PatternSpec::WithOrder { surface, order } => TermPattern::new(surface, order),
        })
        .collect();
    AhoCorasick::build(patterns)
}

#[derive(Deserialize)]
struct ScanTermsReq {
    surfaces: Vec<PatternSpec>,
    text: String,
    #[serde(default = "default_true")]
    select: bool,
    #[serde(default)]
    include_utf16: bool,
}

#[derive(Deserialize)]
struct AcScanReq {
    text: String,
    #[serde(default = "default_true")]
    select: bool,
    #[serde(default)]
    include_utf16: bool,
}

fn default_true() -> bool {
    true
}

#[derive(Serialize)]
struct MatchDto {
    start: usize,
    end: usize,
    order: usize,
    pattern_idx: usize,
    #[serde(skip_serializing_if = "Option::is_none")]
    utf16_start: Option<usize>,
    #[serde(skip_serializing_if = "Option::is_none")]
    utf16_end: Option<usize>,
}

fn format_matches(matches: Vec<RawMatch>, text: &str, include_utf16: bool) -> Vec<MatchDto> {
    let u16_map = include_utf16.then(|| build_scalar_to_utf16_map(text));
    matches
        .into_iter()
        .map(|m| MatchDto {
            start: m.start,
            end: m.end,
            order: m.order,
            pattern_idx: m.pattern_idx,
            utf16_start: u16_map.as_ref().map(|v| v[m.start]),
            utf16_end: u16_map.as_ref().map(|v| v[m.end]),
        })
        .collect()
}

pub fn handle_scan_terms_json(input: &str) -> Result<String, String> {
    let req: ScanTermsReq = serde_json::from_str(input).map_err(|e| e.to_string())?;
    let ac = build_automaton_from_specs(req.surfaces);
    let matches = if req.select {
        ac.scan_and_select(&req.text)
    } else {
        ac.find_all_matches(&req.text)
    };
    let out = format_matches(matches, &req.text, req.include_utf16);
    serde_json::to_string(&out).map_err(|e| e.to_string())
}

#[derive(Deserialize)]
struct ScalarToUtf16Req {
    text: String,
    scalar: usize,
}

#[derive(Serialize)]
struct ScalarToUtf16Resp {
    utf16: usize,
}

pub fn handle_scalar_to_utf16_json(input: &str) -> Result<String, String> {
    let req: ScalarToUtf16Req = serde_json::from_str(input).map_err(|e| e.to_string())?;
    let resp = ScalarToUtf16Resp {
        utf16: scalar_to_utf16(&req.text, req.scalar),
    };
    serde_json::to_string(&resp).map_err(|e| e.to_string())
}

#[derive(Deserialize)]
struct Utf16ToScalarReq {
    text: String,
    utf16: usize,
}

#[derive(Serialize)]
struct Utf16ToScalarResp {
    scalar: usize,
}

pub fn handle_utf16_to_scalar_json(input: &str) -> Result<String, String> {
    let req: Utf16ToScalarReq = serde_json::from_str(input).map_err(|e| e.to_string())?;
    let resp = Utf16ToScalarResp {
        scalar: utf16_to_scalar(&req.text, req.utf16),
    };
    serde_json::to_string(&resp).map_err(|e| e.to_string())
}

#[derive(Deserialize)]
struct CoordMapsReq {
    text: String,
}

#[derive(Serialize)]
struct CoordMapsResp {
    scalar_len: usize,
    utf16_len: usize,
    scalar_to_utf16: Vec<usize>,
    utf16_to_scalar: Vec<usize>,
}

pub fn handle_coordinate_maps_json(input: &str) -> Result<String, String> {
    let req: CoordMapsReq = serde_json::from_str(input).map_err(|e| e.to_string())?;
    let resp = CoordMapsResp {
        scalar_len: scalar_len(&req.text),
        utf16_len: utf16_len(&req.text),
        scalar_to_utf16: build_scalar_to_utf16_map(&req.text),
        utf16_to_scalar: build_utf16_to_scalar_map(&req.text),
    };
    serde_json::to_string(&resp).map_err(|e| e.to_string())
}

#[derive(Deserialize)]
struct StructureBatchItemReq {
    #[serde(default)]
    segment_id: Option<String>,
    source: String,
    target: String,
}

#[derive(Deserialize)]
struct CheckStructureBatchReq {
    segments: Vec<StructureBatchItemReq>,
    #[serde(default)]
    max_findings: Option<usize>,
    #[serde(default)]
    include_utf16: bool,
}

#[derive(Serialize)]
struct StructureSpanDto {
    start: usize,
    end: usize,
    text: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    utf16_start: Option<usize>,
    #[serde(skip_serializing_if = "Option::is_none")]
    utf16_end: Option<usize>,
}

#[derive(Serialize)]
struct StructureFindingDto {
    rule_id: &'static str,
    source_span: Option<StructureSpanDto>,
    target_span: Option<StructureSpanDto>,
}

#[derive(Serialize)]
struct StructureLayoutDto {
    source_paragraphs: usize,
    target_paragraphs: usize,
    source_lines: usize,
    target_lines: usize,
}

#[derive(Serialize)]
struct StructureSegmentResultDto {
    index: usize,
    segment_id: Option<String>,
    findings: Vec<StructureFindingDto>,
    omitted_findings: usize,
    layout: StructureLayoutDto,
}

#[derive(Serialize)]
struct CheckStructureBatchResp {
    check_version: &'static str,
    checks: &'static [&'static str],
    segments: Vec<StructureSegmentResultDto>,
}

fn format_structure_span_dto(
    span: StructureSpan,
    u16_map: Option<&[usize]>,
) -> StructureSpanDto {
    StructureSpanDto {
        utf16_start: u16_map.map(|m| m[span.start]),
        utf16_end: u16_map.map(|m| m[span.end]),
        start: span.start,
        end: span.end,
        text: span.text,
    }
}

pub fn handle_check_structure_batch_json(input: &str) -> Result<String, String> {
    let req: CheckStructureBatchReq = serde_json::from_str(input).map_err(|e| e.to_string())?;
    let reports = {
        let pairs: Vec<(&str, &str)> = req
            .segments
            .iter()
            .map(|item| (item.source.as_str(), item.target.as_str()))
            .collect();
        check_segments_batch(&pairs)
    };
    let mut results = Vec::with_capacity(reports.len());
    for (index, (item, report)) in req.segments.into_iter().zip(reports).enumerate() {
        let total_findings = report.findings.len();
        let keep_len = req
            .max_findings
            .map_or(total_findings, |cap| total_findings.min(cap));
        let omitted_findings = total_findings - keep_len;
        let kept: Vec<_> = report.findings.into_iter().take(keep_len).collect();
        let src_u16 = (req.include_utf16 && kept.iter().any(|f| f.source_span.is_some()))
            .then(|| build_scalar_to_utf16_map(&item.source));
        let tgt_u16 = (req.include_utf16 && kept.iter().any(|f| f.target_span.is_some()))
            .then(|| build_scalar_to_utf16_map(&item.target));
        let findings = kept
            .into_iter()
            .map(|f| StructureFindingDto {
                rule_id: f.rule_id,
                source_span: f
                    .source_span
                    .map(|s| format_structure_span_dto(s, src_u16.as_deref())),
                target_span: f
                    .target_span
                    .map(|s| format_structure_span_dto(s, tgt_u16.as_deref())),
            })
            .collect();
        results.push(StructureSegmentResultDto {
            index,
            segment_id: item.segment_id,
            findings,
            omitted_findings,
            layout: StructureLayoutDto {
                source_paragraphs: report.layout.source_paragraphs,
                target_paragraphs: report.layout.target_paragraphs,
                source_lines: report.layout.source_lines,
                target_lines: report.layout.target_lines,
            },
        });
    }
    let resp = CheckStructureBatchResp {
        check_version: STRUCTURE_CHECK_VERSION,
        checks: STRUCTURE_CHECKS,
        segments: results,
    };
    serde_json::to_string(&resp).map_err(|e| e.to_string())
}

pub fn handle_formats_parse_v1_json(input: &str) -> Result<String, String> {
    Ok(formats_parse_v1_json(input))
}

pub fn handle_formats_export_v1_json(input: &str) -> Result<String, String> {
    Ok(formats_export_v1_json(input))
}

pub fn handle_formats_validate_slots_v1_json(input: &str) -> Result<String, String> {
    Ok(formats_validate_slots_v1_json(input))
}

pub fn handle_formats_srt_qa_v1_json(input: &str) -> Result<String, String> {
    Ok(formats_srt_qa_v1_json(input))
}

pub fn handle_formats_export_proofsheet_v1_json(input: &str) -> Result<String, String> {
    Ok(formats_export_proofsheet_v1_json(input))
}

pub fn handle_rfc4180_parse_rows_v1_json(input: &str) -> Result<String, String> {
    Ok(rfc4180_parse_rows_v1_json(input))
}

pub fn handle_rfc4180_format_rows_v1_json(input: &str) -> Result<String, String> {
    Ok(rfc4180_format_rows_v1_json(input))
}

// ---------------------------------------------------------------------------
// Exported WASM Entrypoints
// ---------------------------------------------------------------------------

unsafe fn dispatch_json(
    ptr: *const u8,
    len: usize,
    handler: fn(&str) -> Result<String, String>,
) -> u32 {
    let input = match unsafe { read_utf8_slice(ptr, len) } {
        Ok(s) => s,
        Err(err) => return set_error(err),
    };
    match handler(input) {
        Ok(json) => {
            set_result_bytes(json.into_bytes());
            0
        }
        Err(err) => set_error(err),
    }
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn wasm_text_spans(ptr: *const u8, len: usize) -> u32 {
    unsafe { dispatch_json(ptr, len, handle_text_spans_json) }
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn wasm_segment_text(ptr: *const u8, len: usize) -> u32 {
    unsafe { dispatch_json(ptr, len, handle_segment_text_json) }
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn wasm_pair_segments(ptr: *const u8, len: usize) -> u32 {
    unsafe { dispatch_json(ptr, len, handle_pair_segments_json) }
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn wasm_pair_segments_with_gaps(ptr: *const u8, len: usize) -> u32 {
    unsafe { dispatch_json(ptr, len, handle_pair_segments_with_gaps_json) }
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn wasm_scan_terms(ptr: *const u8, len: usize) -> u32 {
    unsafe { dispatch_json(ptr, len, handle_scan_terms_json) }
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn wasm_scalar_to_utf16(ptr: *const u8, len: usize) -> u32 {
    unsafe { dispatch_json(ptr, len, handle_scalar_to_utf16_json) }
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn wasm_utf16_to_scalar(ptr: *const u8, len: usize) -> u32 {
    unsafe { dispatch_json(ptr, len, handle_utf16_to_scalar_json) }
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn wasm_coordinate_maps(ptr: *const u8, len: usize) -> u32 {
    unsafe { dispatch_json(ptr, len, handle_coordinate_maps_json) }
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn wasm_check_structure_batch(ptr: *const u8, len: usize) -> u32 {
    unsafe { dispatch_json(ptr, len, handle_check_structure_batch_json) }
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn wasm_anchor_extract_v1(ptr: *const u8, len: usize) -> u32 {
    unsafe {
        dispatch_json(ptr, len, |input| {
            Ok(wuwaterm_text_kernel::anchor::anchor_extract_v1_json(input))
        })
    }
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn wasm_lqa_scan_v1(ptr: *const u8, len: usize) -> u32 {
    unsafe {
        dispatch_json(ptr, len, |input| {
            Ok(wuwaterm_text_kernel::consistency_lqa::lqa_scan_v1_json(input))
        })
    }
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn wasm_lqa_plan_v1(ptr: *const u8, len: usize) -> u32 {
    unsafe {
        dispatch_json(ptr, len, |input| {
            Ok(wuwaterm_text_kernel::consistency_lqa::lqa_plan_v1_json(input))
        })
    }
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn wasm_tm_dispatch(ptr: *const u8, len: usize) -> u32 {
    unsafe {
        dispatch_json(ptr, len, |input| {
            Ok(wuwaterm_text_kernel::tm::dispatch(input))
        })
    }
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn wasm_formats_parse_v1(ptr: *const u8, len: usize) -> u32 {
    unsafe { dispatch_json(ptr, len, handle_formats_parse_v1_json) }
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn wasm_formats_export_v1(ptr: *const u8, len: usize) -> u32 {
    unsafe { dispatch_json(ptr, len, handle_formats_export_v1_json) }
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn wasm_formats_validate_slots_v1(ptr: *const u8, len: usize) -> u32 {
    unsafe { dispatch_json(ptr, len, handle_formats_validate_slots_v1_json) }
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn wasm_formats_srt_qa_v1(ptr: *const u8, len: usize) -> u32 {
    unsafe { dispatch_json(ptr, len, handle_formats_srt_qa_v1_json) }
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn wasm_formats_export_proofsheet_v1(ptr: *const u8, len: usize) -> u32 {
    unsafe { dispatch_json(ptr, len, handle_formats_export_proofsheet_v1_json) }
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn wasm_rfc4180_parse_rows_v1(ptr: *const u8, len: usize) -> u32 {
    unsafe { dispatch_json(ptr, len, handle_rfc4180_parse_rows_v1_json) }
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn wasm_rfc4180_format_rows_v1(ptr: *const u8, len: usize) -> u32 {
    unsafe { dispatch_json(ptr, len, handle_rfc4180_format_rows_v1_json) }
}

/// Build a reusable Aho–Corasick automaton in WASM memory.
/// Returns a 1-based handle on success, or `0` on error (error text in result buffer).
#[unsafe(no_mangle)]
pub unsafe extern "C" fn wasm_ac_create(ptr: *const u8, len: usize) -> u32 {
    let input = match unsafe { read_utf8_slice(ptr, len) } {
        Ok(s) => s,
        Err(err) => {
            set_result_bytes(err.into_bytes());
            return 0;
        }
    };
    let specs: Vec<PatternSpec> = match serde_json::from_str(input) {
        Ok(s) => s,
        Err(err) => {
            set_result_bytes(err.to_string().into_bytes());
            return 0;
        }
    };
    let ac = build_automaton_from_specs(specs);
    let stats = serde_json::json!({
        "pattern_count": ac.patterns().len(),
        "state_count": ac.state_count(),
        "memory_usage": ac.memory_usage(),
    });
    let handle = match AUTOMATONS.with(|table| table.insert(ac)) {
        Ok(handle) => handle,
        Err(err) => {
            set_result_bytes(err.message("automaton").into_bytes());
            return 0;
        }
    };
    let _ = set_ok_json(&stats);
    handle
}

#[unsafe(no_mangle)]
pub unsafe extern "C" fn wasm_ac_scan_terms(handle: u32, ptr: *const u8, len: usize) -> u32 {
    let input = match unsafe { read_utf8_slice(ptr, len) } {
        Ok(s) => s,
        Err(err) => return set_error(err),
    };
    let req: AcScanReq = match serde_json::from_str(input) {
        Ok(r) => r,
        Err(err) => return set_error(err.to_string()),
    };
    match AUTOMATONS.with(|table| {
        table.with(handle, |ac| {
            let matches = if req.select {
                ac.scan_and_select(&req.text)
            } else {
                ac.find_all_matches(&req.text)
            };
            let out = format_matches(matches, &req.text, req.include_utf16);
            set_ok_json(&out)
        })
    }) {
        Ok(status) => status,
        Err(err) => set_error(err.message("automaton")),
    }
}

#[unsafe(no_mangle)]
pub extern "C" fn wasm_ac_free(handle: u32) -> u32 {
    match AUTOMATONS.with(|table| table.remove(handle)) {
        Ok(()) => {
            set_result_bytes(Vec::new());
            0
        }
        Err(err) => set_error(err.message("automaton")),
    }
}

fn code_error(code: &str) -> String {
    serde_json::json!({"ok":false,"error":{"code":code}}).to_string()
}

/// Open a consistency-review session: parse the snapshot and run the analysis
/// once. Returns a 1-based handle, or `0` with an error envelope in the result
/// buffer.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn wasm_lqa_open(ptr: *const u8, len: usize) -> u32 {
    let input = match unsafe { read_utf8_slice(ptr, len) } {
        Ok(s) => s,
        Err(err) => {
            set_result_bytes(err.into_bytes());
            return 0;
        }
    };
    let session = match LqaSession::open(input) {
        Ok(session) => session,
        Err(code) => {
            set_result_bytes(code_error(code).into_bytes());
            return 0;
        }
    };
    match LQA_SESSIONS.with(|table| table.insert(session)) {
        Ok(handle) => {
            set_result_bytes(Vec::new());
            handle
        }
        Err(err) => {
            set_result_bytes(err.message("LQA session").into_bytes());
            0
        }
    }
}

/// Scan with a cached session. Input is `{ "include_anchor_renderings": bool }`.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn wasm_lqa_scan_handle(handle: u32, ptr: *const u8, len: usize) -> u32 {
    let input = match unsafe { read_utf8_slice(ptr, len) } {
        Ok(s) => s,
        Err(err) => return set_error(err),
    };
    match LQA_SESSIONS.with(|table| table.with(handle, |session| session.scan_json(input))) {
        Ok(envelope) => {
            set_result_bytes(envelope.into_bytes());
            0
        }
        Err(err) => set_error(err.message("LQA session")),
    }
}

/// Plan with a cached session. Input is
/// `{ source, replacement, segment_indices, omit_expected_target? }`.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn wasm_lqa_plan_handle(handle: u32, ptr: *const u8, len: usize) -> u32 {
    let input = match unsafe { read_utf8_slice(ptr, len) } {
        Ok(s) => s,
        Err(err) => return set_error(err),
    };
    match LQA_SESSIONS.with(|table| table.with(handle, |session| session.plan_json(input))) {
        Ok(envelope) => {
            set_result_bytes(envelope.into_bytes());
            0
        }
        Err(err) => set_error(err.message("LQA session")),
    }
}

#[unsafe(no_mangle)]
pub extern "C" fn wasm_lqa_free(handle: u32) -> u32 {
    match LQA_SESSIONS.with(|table| table.remove(handle)) {
        Ok(()) => {
            set_result_bytes(Vec::new());
            0
        }
        Err(err) => set_error(err.message("LQA session")),
    }
}

/// Open a structured-format document: parse the raw text once and keep it.
/// Returns a 1-based handle (or `0`) and the `formats_parse` envelope in the
/// result buffer.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn wasm_formats_open(ptr: *const u8, len: usize) -> u32 {
    let input = match unsafe { read_utf8_slice(ptr, len) } {
        Ok(s) => s,
        Err(err) => {
            set_result_bytes(err.into_bytes());
            return 0;
        }
    };
    let document = match FormatsDocument::open(input) {
        Ok(document) => document,
        Err(err) => {
            set_result_bytes(
                serde_json::json!({"ok":false,"error":err})
                    .to_string()
                    .into_bytes(),
            );
            return 0;
        }
    };
    let envelope = document.parse_envelope();
    match FORMAT_DOCUMENTS.with(|table| table.insert(document)) {
        Ok(handle) => {
            set_result_bytes(envelope.into_bytes());
            handle
        }
        Err(err) => {
            set_result_bytes(err.message("formats document").into_bytes());
            0
        }
    }
}

/// Export a cached document with only the target-side fields.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn wasm_formats_export_handle(
    handle: u32,
    ptr: *const u8,
    len: usize,
) -> u32 {
    let input = match unsafe { read_utf8_slice(ptr, len) } {
        Ok(s) => s,
        Err(err) => return set_error(err),
    };
    match FORMAT_DOCUMENTS.with(|table| table.with(handle, |document| document.export_json(input))) {
        Ok(envelope) => {
            set_result_bytes(envelope.into_bytes());
            0
        }
        Err(err) => set_error(err.message("formats document")),
    }
}

/// Re-scan a cached CSV/TSV document with `{ "columns": { source, target? } }`.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn wasm_formats_reconfigure_csv_handle(
    handle: u32,
    ptr: *const u8,
    len: usize,
) -> u32 {
    let input = match unsafe { read_utf8_slice(ptr, len) } {
        Ok(s) => s,
        Err(err) => return set_error(err),
    };
    match FORMAT_DOCUMENTS.with(|table| table.with_mut(handle, |document| document.reconfigure_json(input))) {
        Ok(envelope) => {
            set_result_bytes(envelope.into_bytes());
            0
        }
        Err(err) => set_error(err.message("formats document")),
    }
}

/// Run `subtitle-qa-v1` against a cached document. Input is the
/// `formats_srt_qa_v1` target-side selection.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn wasm_formats_srt_qa_handle(
    handle: u32,
    ptr: *const u8,
    len: usize,
) -> u32 {
    let input = match unsafe { read_utf8_slice(ptr, len) } {
        Ok(s) => s,
        Err(err) => return set_error(err),
    };
    match FORMAT_DOCUMENTS.with(|table| table.with(handle, |document| document.srt_qa_json(input))) {
        Ok(envelope) => {
            set_result_bytes(envelope.into_bytes());
            0
        }
        Err(err) => set_error(err.message("formats document")),
    }
}

/// Build the `proofsheet-export-v1` sheet for a cached document. Input is the
/// `formats_export_proofsheet_v1` target-side selection.
#[unsafe(no_mangle)]
pub unsafe extern "C" fn wasm_formats_export_proofsheet_handle(
    handle: u32,
    ptr: *const u8,
    len: usize,
) -> u32 {
    let input = match unsafe { read_utf8_slice(ptr, len) } {
        Ok(s) => s,
        Err(err) => return set_error(err),
    };
    match FORMAT_DOCUMENTS
        .with(|table| table.with(handle, |document| document.proofsheet_json(input)))
    {
        Ok(envelope) => {
            set_result_bytes(envelope.into_bytes());
            0
        }
        Err(err) => set_error(err.message("formats document")),
    }
}

#[unsafe(no_mangle)]
pub extern "C" fn wasm_formats_free(handle: u32) -> u32 {
    match FORMAT_DOCUMENTS.with(|table| table.remove(handle)) {
        Ok(()) => {
            set_result_bytes(Vec::new());
            0
        }
        Err(err) => set_error(err.message("formats document")),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn read_result_string() -> String {
        let ptr = wasm_result_ptr();
        let len = wasm_result_len();
        if len == 0 {
            return String::new();
        }
        let slice = unsafe { std::slice::from_raw_parts(ptr, len) };
        String::from_utf8(slice.to_vec()).expect("valid utf8 result")
    }

    #[test]
    fn json_segment_and_utf16_coordinates_work() {
        let out = handle_segment_text_json(
            r#"{"text":"🌊甲。\n\n乙。","limit":1800,"include_utf16":true}"#,
        )
        .expect("segment ok");
        let parsed: Value = serde_json::from_str(&out).expect("valid json");
        let arr = parsed.as_array().expect("array");
        assert_eq!(arr.len(), 1);
        assert_eq!(arr[0]["start"], 0);
        assert_eq!(arr[0]["end"], 7);
        assert_eq!(arr[0]["utf16_start"], 0);
        assert_eq!(arr[0]["utf16_end"], 8); // 🌊 takes 2 UTF-16 code units
    }

    #[test]
    fn json_pair_rejects_boolean_non_array_and_out_of_range_ints() {
        let err = handle_pair_segments_json(r#"{"source":"a","target":"b","alignments":"bad"}"#)
            .unwrap_err();
        assert!(err.contains("array"));

        let err2 = handle_pair_segments_json(
            r#"{"source":"a","target":"b","alignments":[{"source":{"start":false,"end":1,"text":"a"},"target":null}]}"#,
        )
        .unwrap_err();
        assert!(err2.contains("integers"));

        // Negative and > i64::MAX (u64::MAX) values must be rejected without truncation.
        let err3 = handle_pair_segments_json(
            r#"{"source":"a","target":"b","alignments":[{"source":{"start":-1,"end":1,"text":"a"},"target":null}]}"#,
        )
        .unwrap_err();
        assert!(err3.contains("out of bounds"));

        let err4 = handle_pair_segments_json(
            r#"{"source":"a","target":"b","alignments":[{"source":{"start":0,"end":18446744073709551615,"text":"a"},"target":null}]}"#,
        )
        .unwrap_err();
        assert!(err4.contains("out of bounds"));

        let err5 = handle_pair_segments_json(
            r#"{"source":"a","target":"b","limit":18446744073709551615}"#,
        )
        .unwrap_err();
        assert!(err5.contains("out of bounds"));

        assert!(checked_i64_to_usize(-1, "oob").is_err());
        assert_eq!(checked_i64_to_usize(42, "oob"), Ok(42));
    }

    #[test]
    fn json_scan_terms_preserves_overlaps_and_utf16() {
        let out = handle_scan_terms_json(
            r#"{"surfaces":["声骸","声骸技能","技能"],"text":"🌊声骸技能","select":true,"include_utf16":true}"#,
        )
        .expect("scan ok");
        let parsed: Value = serde_json::from_str(&out).expect("valid json");
        let arr = parsed.as_array().expect("array");
        assert_eq!(arr.len(), 1);
        assert_eq!(arr[0]["start"], 1);
        assert_eq!(arr[0]["end"], 5);
        assert_eq!(arr[0]["order"], 1);
        assert_eq!(arr[0]["utf16_start"], 2);
        assert_eq!(arr[0]["utf16_end"], 6);
    }

    #[test]
    fn wasm_abi_validates_live_allocations_and_safe_dealloc() {
        // 1. Null and forged pointers must be rejected before dereferencing.
        assert_eq!(unsafe { wasm_segment_text(std::ptr::null(), 4) }, 1);
        assert!(read_result_string().contains("null"));

        let stack_buf = *b"{\"text\":\"abc\"}";
        assert_eq!(
            unsafe { wasm_segment_text(stack_buf.as_ptr(), stack_buf.len()) },
            1
        );
        assert!(read_result_string().contains("live WASM allocation"));

        // 2. Valid allocation is zero-initialized (safe to read before host writes),
        //    and over-length read is rejected.
        let payload = br#"{"text":"abc","limit":1800}"#;
        let ptr = wasm_alloc(payload.len());
        assert!(!ptr.is_null());
        assert_eq!(
            unsafe { read_utf8_slice(ptr, 4) }.expect("zeroed bytes are valid utf8"),
            "\0\0\0\0"
        );
        unsafe {
            std::ptr::copy_nonoverlapping(payload.as_ptr(), ptr, payload.len());
        }
        assert_eq!(unsafe { wasm_segment_text(ptr, payload.len() + 1) }, 1);
        assert!(read_result_string().contains("live WASM allocation"));

        assert_eq!(unsafe { wasm_segment_text(ptr, payload.len()) }, 0);
        assert!(read_result_string().contains("\"end\":3"));

        // 3. Dealloc with mismatched length uses recorded layout; double-free & invalid ptr are safe no-ops.
        unsafe {
            wasm_dealloc(ptr, payload.len() + 999);
            wasm_dealloc(ptr, payload.len());
            wasm_dealloc(stack_buf.as_ptr() as *mut u8, stack_buf.len());
        }

        // 4. Freed pointer is rejected on subsequent calls.
        assert_eq!(unsafe { wasm_segment_text(ptr, payload.len()) }, 1);
        assert!(read_result_string().contains("live WASM allocation"));
        assert_eq!(unsafe { wasm_ac_create(ptr, payload.len()) }, 0);
        assert!(read_result_string().contains("live WASM allocation"));
    }

    #[test]
    fn json_pair_segments_with_gaps_returns_version_and_utf16() {
        let out = handle_pair_segments_with_gaps_json(
            r#"{"source":"🌊甲。\n\n乙。","target":"A.","include_utf16":true,"alignments":[{"source":{"start":0,"end":3,"text":"🌊甲。"},"target":{"start":0,"end":2,"text":"A."}}]}"#,
        )
        .expect("gap pair ok");
        let parsed: Value = serde_json::from_str(&out).expect("valid json");
        assert_eq!(parsed["version"], "segmentation-v1-gaps");
        let pairs = parsed["pairs"].as_array().expect("pairs array");
        assert_eq!(pairs.len(), 2);
        assert_eq!(pairs[0]["status"], "ready");
        assert_eq!(pairs[0]["source"]["utf16_core_end"], 4);
        assert_eq!(pairs[1]["status"], "untranslated");
    }

    #[test]
    fn json_check_structure_batch_handles_facets_utf16_and_truncation() {
        let out = handle_check_structure_batch_json(
            r#"{
                "segments": [
                    {"segment_id": "s1", "source": "🌊暴击率 +20%", "target": "🌊CRIT Rate −20%"},
                    {"source": "获得1.5万星声", "target": "Obtain 15,000 Astrite"},
                    {"segment_id": "s3", "source": "1 2 3", "target": "none"}
                ],
                "max_findings": 2,
                "include_utf16": true
            }"#,
        )
        .expect("structure batch ok");
        let parsed: Value = serde_json::from_str(&out).expect("valid json");
        assert_eq!(parsed["check_version"], "structure-check-v1");
        let segs = parsed["segments"].as_array().expect("segments array");
        assert_eq!(segs.len(), 3);

        // Segment 0: astral prefix 🌊 shifts UTF-16 by +1 over scalar offset
        assert_eq!(segs[0]["segment_id"], "s1");
        assert_eq!(segs[0]["omitted_findings"], 0);
        let f0 = segs[0]["findings"].as_array().expect("findings");
        assert_eq!(f0.len(), 2);
        assert_eq!(f0[0]["rule_id"], "number_missing");
        assert_eq!(f0[0]["source_span"]["text"], "+20%");
        assert_eq!(f0[0]["source_span"]["start"], 5);
        assert_eq!(f0[0]["source_span"]["utf16_start"], 6);
        assert!(f0[0]["target_span"].is_null());
        assert_eq!(f0[1]["rule_id"], "number_unexpected");
        assert_eq!(f0[1]["target_span"]["text"], "−20%");
        assert!(f0[1]["source_span"].is_null());

        // Segment 1: exact arbitrary-precision decimal 1.5万 == 15,000
        assert!(segs[1]["segment_id"].is_null());
        assert_eq!(segs[1]["findings"].as_array().unwrap().len(), 0);

        // Segment 2: max_findings=2 truncates 3 missing numbers to 2 + omitted_findings=1
        assert_eq!(segs[2]["findings"].as_array().unwrap().len(), 2);
        assert_eq!(segs[2]["omitted_findings"], 1);
    }

    #[test]
    fn wasm_version_exposes_capabilities_and_formats_handlers_work() {
        assert_eq!(wasm_version(), 0);
        let ver: Value = serde_json::from_str(&read_result_string()).expect("valid version json");
        assert_eq!(ver["version"], KERNEL_VERSION);
        assert_eq!(ver["structured_formats_version"], STRUCTURED_FORMATS_VERSION);
        let caps = ver["capabilities"].as_array().expect("capabilities array");
        assert!(caps.iter().any(|c| c == "structured-formats-v1"));

        let parsed_out = handle_formats_parse_v1_json(
            r#"{"raw":"1\n00:00:01,000 --> 00:00:03,000\n今汐\n","filename":"ep01.srt"}"#,
        )
        .expect("parse ok");
        let parsed: Value = serde_json::from_str(&parsed_out).expect("valid json");
        assert_eq!(parsed["ok"], true);
        assert_eq!(parsed["data"]["source"], "今汐");
        assert_eq!(parsed["data"]["srt_metrics"][0]["duration_ms"], 2000);

        let exported_out = handle_formats_export_v1_json(
            r#"{"raw":"1\n00:00:01,000 --> 00:00:03,000\n今汐\n","filename":"ep01.srt","target":"Jinhsi"}"#,
        )
        .expect("export ok");
        let exported: Value = serde_json::from_str(&exported_out).expect("valid json");
        assert_eq!(exported["ok"], true);
        assert_eq!(
            exported["data"]["content"],
            "1\n00:00:01,000 --> 00:00:03,000\nJinhsi\n"
        );

        let validated_out = handle_formats_validate_slots_v1_json(
            r#"{"raw":"1\n00:00:01,000 --> 00:00:03,000\n今汐\n","kind":"srt","target":"Line1\n\nLine2"}"#,
        )
        .expect("validate ok");
        let validated: Value = serde_json::from_str(&validated_out).expect("valid json");
        assert_eq!(validated["ok"], false);
        assert_eq!(validated["error"]["code"], "structured_export_alignment_mismatch");

        let rows_out = handle_rfc4180_parse_rows_v1_json(
            r#"{"raw":"source,target\r\n\"今汐, 令尹\",Jinhsi\r\n","delimiter":","}"#,
        )
        .expect("rfc4180 parse ok");
        let rows: Value = serde_json::from_str(&rows_out).expect("valid json");
        assert_eq!(rows["ok"], true);
        assert_eq!(rows["data"]["rows"][1]["values"][0], "今汐, 令尹");

        let fmt_out = handle_rfc4180_format_rows_v1_json(
            r#"{"rows":[["source","target"],["今汐, 令尹","Jinhsi"]],"delimiter":","}"#,
        )
        .expect("rfc4180 format ok");
        let fmt: Value = serde_json::from_str(&fmt_out).expect("valid json");
        assert_eq!(fmt["ok"], true);
        assert_eq!(fmt["data"]["content"], "source,target\r\n\"今汐, 令尹\",Jinhsi\r\n");

        assert_eq!(unsafe { wasm_formats_parse_v1(std::ptr::null(), 4) }, 1);
    }

    fn with_input<T>(payload: &str, run: impl FnOnce(*const u8, usize) -> T) -> T {
        let ptr = wasm_alloc(payload.len());
        assert!(!ptr.is_null());
        unsafe {
            std::ptr::copy_nonoverlapping(payload.as_ptr(), ptr, payload.len());
        }
        let out = run(ptr, payload.len());
        unsafe { wasm_dealloc(ptr, payload.len()) };
        out
    }

    #[test]
    fn manuscript_queries_require_a_live_session_handle() {
        let open =
            r#"{"op":"open","key":"11111111111111111111111111111111","source":"甲","target":""}"#;
        let handle = with_input(open, |ptr, len| unsafe {
            wasm_manuscript_session_open(ptr, len)
        });
        assert_ne!(handle, 0);
        let call = |request| {
            with_input(request, |ptr, len| unsafe {
                wasm_manuscript_session_call(handle, ptr, len)
            })
        };
        assert_eq!(call(r#"{"op":"review_keys","ranges":[]}"#), 0);
        assert_eq!(read_result_string(), "[]");
        assert_eq!(wasm_manuscript_session_free(handle), 0);
        assert_eq!(call(r#"{"op":"info"}"#), 1);
    }

    #[test]
    fn lqa_session_handle_lifecycle_and_equivalence() {
        let snapshot = r#"{"direction":"en","segments":[{"source":"心：来了。","target":"Heart: Here."},{"source":"心：走了。","target":"Hsin: Gone."}]}"#;
        let handle = with_input(snapshot, |ptr, len| unsafe { wasm_lqa_open(ptr, len) });
        assert!(handle > 0, "{}", read_result_string());

        let stateless_scan = with_input(snapshot, |ptr, len| {
            assert_eq!(unsafe { wasm_lqa_scan_v1(ptr, len) }, 0);
            read_result_string()
        });
        let handle_scan = with_input("{}", |ptr, len| {
            assert_eq!(unsafe { wasm_lqa_scan_handle(handle, ptr, len) }, 0);
            read_result_string()
        });
        assert_eq!(handle_scan, stateless_scan);

        let anchored = with_input(r#"{"include_anchor_renderings":true}"#, |ptr, len| {
            assert_eq!(unsafe { wasm_lqa_scan_handle(handle, ptr, len) }, 0);
            read_result_string()
        });
        let anchored: Value = serde_json::from_str(&anchored).unwrap();
        assert_eq!(
            anchored["data"]["anchor_renderings"]["renderings"],
            serde_json::json!([["心", "Heart"], ["心", "Hsin"]])
        );

        let plan_request = r#"{"source":"心","replacement":"Hsin","segment_indices":[0]}"#;
        let stateless_plan = with_input(
            &format!(
                r#"{{"snapshot":{snapshot},"source":"心","replacement":"Hsin","segment_indices":[0]}}"#
            ),
            |ptr, len| {
                assert_eq!(unsafe { wasm_lqa_plan_v1(ptr, len) }, 0);
                read_result_string()
            },
        );
        let handle_plan = with_input(plan_request, |ptr, len| {
            assert_eq!(unsafe { wasm_lqa_plan_handle(handle, ptr, len) }, 0);
            read_result_string()
        });
        assert_eq!(handle_plan, stateless_plan);

        assert_eq!(wasm_lqa_free(handle), 0);
        with_input(plan_request, |ptr, len| {
            assert_eq!(unsafe { wasm_lqa_plan_handle(handle, ptr, len) }, 1);
        });
        assert!(read_result_string().contains("not found"));
        assert_eq!(wasm_lqa_free(handle), 1);
        with_input("{}", |ptr, len| {
            assert_eq!(unsafe { wasm_lqa_scan_handle(0, ptr, len) }, 1);
        });
        assert!(read_result_string().contains("invalid LQA session handle 0"));
    }

    #[test]
    fn handle_tables_reject_overflow_and_reuse_freed_slots() {
        let snapshot = r#"{"direction":"en","segments":[]}"#;
        let mut handles = Vec::new();
        for _ in 0..MAX_DOCUMENT_SLOTS {
            let handle = with_input(snapshot, |ptr, len| unsafe { wasm_lqa_open(ptr, len) });
            assert!(handle > 0, "{}", read_result_string());
            handles.push(handle);
        }
        let overflow = with_input(snapshot, |ptr, len| unsafe { wasm_lqa_open(ptr, len) });
        assert_eq!(overflow, 0);
        assert!(read_result_string().contains("full"));

        assert_eq!(wasm_lqa_free(handles[0]), 0);
        let reused = with_input(snapshot, |ptr, len| unsafe { wasm_lqa_open(ptr, len) });
        assert!(reused > 0, "{}", read_result_string());
        assert_ne!(reused, handles[0], "a reused slot must carry a new generation");
        for handle in handles.into_iter().skip(1) {
            assert_eq!(wasm_lqa_free(handle), 0);
        }
        assert_eq!(wasm_lqa_free(reused), 0);
    }

    #[test]
    fn stale_handles_are_rejected_after_slot_reuse() {
        let snapshot = r#"{"direction":"en","segments":[{"source":"心：来了。","target":"Heart: Here."},{"source":"心：走了。","target":"Hsin: Gone."}]}"#;
        let stale = with_input(snapshot, |ptr, len| unsafe { wasm_lqa_open(ptr, len) });
        assert!(stale > 0, "{}", read_result_string());
        assert_eq!(wasm_lqa_free(stale), 0);
        let fresh = with_input(snapshot, |ptr, len| unsafe { wasm_lqa_open(ptr, len) });
        assert!(fresh > 0, "{}", read_result_string());
        assert_ne!(fresh, stale);

        // The stale handle cannot read, plan or free the new occupant.
        with_input("{}", |ptr, len| {
            assert_eq!(unsafe { wasm_lqa_scan_handle(stale, ptr, len) }, 1);
        });
        with_input(
            r#"{"source":"心","replacement":"Hsin","segment_indices":[0]}"#,
            |ptr, len| assert_eq!(unsafe { wasm_lqa_plan_handle(stale, ptr, len) }, 1),
        );
        assert_eq!(wasm_lqa_free(stale), 1);
        with_input("{}", |ptr, len| {
            assert_eq!(unsafe { wasm_lqa_scan_handle(fresh, ptr, len) }, 0);
        });
        assert_eq!(wasm_lqa_free(fresh), 0);

        // Same rule for format documents: a stale handle cannot export,
        // reconfigure or free the reused slot.
        let open = serde_json::json!({
            "raw": "src,tgt\n甲,乙\n丙,丁\n",
            "kind": "csv",
            "columns": { "source": 0, "target": 1 },
        })
        .to_string();
        let stale_doc = with_input(&open, |ptr, len| unsafe { wasm_formats_open(ptr, len) });
        assert!(stale_doc > 0, "{}", read_result_string());
        assert_eq!(wasm_formats_free(stale_doc), 0);
        let fresh_doc = with_input(&open, |ptr, len| unsafe { wasm_formats_open(ptr, len) });
        assert!(fresh_doc > 0, "{}", read_result_string());
        assert_ne!(fresh_doc, stale_doc);

        let export = r#"{"target":"甲\n\n丙"}"#;
        with_input(export, |ptr, len| {
            assert_eq!(unsafe { wasm_formats_export_handle(stale_doc, ptr, len) }, 1);
        });
        with_input(r#"{"columns":{"source":1,"target":0}}"#, |ptr, len| {
            assert_eq!(
                unsafe { wasm_formats_reconfigure_csv_handle(stale_doc, ptr, len) },
                1
            );
        });
        assert_eq!(wasm_formats_free(stale_doc), 1);
        with_input(export, |ptr, len| {
            assert_eq!(unsafe { wasm_formats_export_handle(fresh_doc, ptr, len) }, 0);
        });
        assert_eq!(wasm_formats_free(fresh_doc), 0);

        // And for automata.
        let stale_ac = with_input(r#"["a"]"#, |ptr, len| unsafe { wasm_ac_create(ptr, len) });
        assert!(stale_ac > 0);
        assert_eq!(wasm_ac_free(stale_ac), 0);
        let fresh_ac = with_input(r#"["a"]"#, |ptr, len| unsafe { wasm_ac_create(ptr, len) });
        assert!(fresh_ac > 0);
        assert_ne!(fresh_ac, stale_ac);
        with_input(r#"{"text":"a"}"#, |ptr, len| {
            assert_eq!(unsafe { wasm_ac_scan_terms(stale_ac, ptr, len) }, 1);
        });
        assert_eq!(wasm_ac_free(stale_ac), 1);
        assert_eq!(wasm_ac_free(fresh_ac), 0);
    }

    #[test]
    fn srt_qa_and_proofsheet_handles_match_stateless_calls() {
        let raw = "1\n00:00:01,000 --> 00:00:03,000\n今汐\n\n2\n00:00:03,000 --> 00:00:04,000\n长离\n";
        let open = serde_json::json!({ "raw": raw, "filename": "ep01.srt" }).to_string();
        let handle = with_input(&open, |ptr, len| unsafe { wasm_formats_open(ptr, len) });
        assert!(handle > 0, "{}", read_result_string());

        let qa = r#"{"target":"Jinhsi\n\nChangli","preset":"cjk_standard"}"#;
        let handled = with_input(qa, |ptr, len| {
            assert_eq!(unsafe { wasm_formats_srt_qa_handle(handle, ptr, len) }, 0);
            read_result_string()
        });
        let stateless = with_input(
            &serde_json::json!({
                "raw": raw,
                "filename": "ep01.srt",
                "target": "Jinhsi\n\nChangli",
                "preset": "cjk_standard",
            })
            .to_string(),
            |ptr, len| {
                assert_eq!(unsafe { wasm_formats_srt_qa_v1(ptr, len) }, 0);
                read_result_string()
            },
        );
        assert_eq!(handled, stateless);
        let qa_envelope: Value = serde_json::from_str(&handled).unwrap();
        assert_eq!(qa_envelope["data"]["qa_version"], "subtitle-qa-v1");
        assert_eq!(qa_envelope["data"]["summary"]["translated_count"], 2);

        let sheet = r#"{"target":"Jinhsi\n\nChangli","eol":"\n","include_bom":false}"#;
        let handled_sheet = with_input(sheet, |ptr, len| {
            assert_eq!(
                unsafe { wasm_formats_export_proofsheet_handle(handle, ptr, len) },
                0
            );
            read_result_string()
        });
        let stateless_sheet = with_input(
            &serde_json::json!({
                "raw": raw,
                "filename": "ep01.srt",
                "target": "Jinhsi\n\nChangli",
                "eol": "\n",
                "include_bom": false,
            })
            .to_string(),
            |ptr, len| {
                assert_eq!(unsafe { wasm_formats_export_proofsheet_v1(ptr, len) }, 0);
                read_result_string()
            },
        );
        assert_eq!(handled_sheet, stateless_sheet);
        let sheet_envelope: Value = serde_json::from_str(&handled_sheet).unwrap();
        assert_eq!(
            sheet_envelope["data"]["proofsheet_version"],
            "proofsheet-export-v1"
        );

        assert_eq!(wasm_formats_free(handle), 0);
        for (payload, call) in [
            (
                qa,
                wasm_formats_srt_qa_handle as unsafe extern "C" fn(u32, *const u8, usize) -> u32,
            ),
            (
                sheet,
                wasm_formats_export_proofsheet_handle
                    as unsafe extern "C" fn(u32, *const u8, usize) -> u32,
            ),
        ] {
            with_input(payload, |ptr, len| assert_eq!(unsafe { call(handle, ptr, len) }, 1));
            assert!(read_result_string().contains("not found"));
        }
    }

    #[test]
    fn formats_document_handle_matches_stateless_export() {
        let raw = "1\n00:00:01,000 --> 00:00:03,000\n今汐\n";
        let open = serde_json::json!({ "raw": raw, "filename": "ep01.srt" }).to_string();
        let handle = with_input(&open, |ptr, len| unsafe { wasm_formats_open(ptr, len) });
        assert!(handle > 0, "{}", read_result_string());
        let parse_envelope: Value = serde_json::from_str(&read_result_string()).unwrap();
        assert_eq!(parse_envelope["data"]["source"], "今汐");

        let export = r#"{"target":"Jinhsi"}"#;
        let handled = with_input(export, |ptr, len| {
            assert_eq!(unsafe { wasm_formats_export_handle(handle, ptr, len) }, 0);
            read_result_string()
        });
        let stateless = with_input(
            &serde_json::json!({ "raw": raw, "filename": "ep01.srt", "target": "Jinhsi" })
                .to_string(),
            |ptr, len| {
                assert_eq!(unsafe { wasm_formats_export_v1(ptr, len) }, 0);
                read_result_string()
            },
        );
        assert_eq!(handled, stateless);

        // Column switching only applies to delimited documents.
        let rejected = with_input(r#"{"columns":{"source":0}}"#, |ptr, len| {
            assert_eq!(
                unsafe { wasm_formats_reconfigure_csv_handle(handle, ptr, len) },
                0
            );
            read_result_string()
        });
        let rejected: Value = serde_json::from_str(&rejected).unwrap();
        assert_eq!(rejected["error"]["code"], "structured_invalid_request");

        assert_eq!(wasm_formats_free(handle), 0);
        with_input(export, |ptr, len| {
            assert_eq!(unsafe { wasm_formats_export_handle(handle, ptr, len) }, 1);
        });
        assert!(read_result_string().contains("not found"));
    }

    #[test]
    fn wasm_manuscript_hot_path_exports_and_scratch_buffer_work() {
        let scratch = wasm_input_buf_ptr();
        let cap = wasm_input_buf_cap();
        assert!(!scratch.is_null());
        assert_eq!(cap, INPUT_SCRATCH_CAP);
        assert_eq!((scratch as usize) % 4, 0);

        // Scratch buffer is accepted by read_utf8_slice up to cap and rejected past cap.
        let open = r#"{"op":"open","key":"11111111111111111111111111111111","source":"甲🌙乙","target":"A🌊B"}"#;
        unsafe {
            std::ptr::copy_nonoverlapping(open.as_ptr(), scratch, open.len());
        }
        assert_eq!(unsafe { wasm_manuscript_session_open(scratch, cap + 1) }, 0);
        assert!(read_result_string().contains("live WASM allocation"));

        let handle = unsafe { wasm_manuscript_session_open(scratch, open.len()) };
        assert_ne!(handle, 0);

        // Coordinate mapping: BMP and surrogate boundaries + fail-closed mid-surrogate.
        assert_eq!(wasm_ms_utf16_to_scalar(handle, 0, 0), 0);
        assert_eq!(wasm_ms_utf16_to_scalar(handle, 0, 1), 1);
        assert_eq!(wasm_ms_utf16_to_scalar(handle, 0, 2), u32::MAX);
        assert!(read_result_string().contains("surrogate"));
        assert_eq!(wasm_ms_utf16_to_scalar(handle, 0, 3), 2);
        assert_eq!(wasm_ms_utf16_to_scalar(handle, 0, 4), 3);
        assert_eq!(wasm_ms_utf16_to_scalar(handle, 0, 5), u32::MAX);

        assert_eq!(wasm_ms_scalar_to_utf16(handle, 0, 0), 0);
        assert_eq!(wasm_ms_scalar_to_utf16(handle, 0, 1), 1);
        assert_eq!(wasm_ms_scalar_to_utf16(handle, 0, 2), 3);
        assert_eq!(wasm_ms_scalar_to_utf16(handle, 0, 3), 4);
        assert_eq!(wasm_ms_scalar_to_utf16(handle, 0, 4), u32::MAX);

        // Batch in-place mapping via scratch buffer.
        let coords = [0u32, 1, 2, 3];
        for (i, c) in coords.iter().enumerate() {
            let bytes = c.to_le_bytes();
            unsafe {
                std::ptr::copy_nonoverlapping(bytes.as_ptr(), scratch.add(i * 4), 4);
            }
        }
        assert_eq!(unsafe { wasm_ms_map_coords(handle, 0, 0, scratch, coords.len()) }, 0);
        let mapped: Vec<u32> = (0..coords.len())
            .map(|i| unsafe {
                let b = std::slice::from_raw_parts(scratch.add(i * 4), 4);
                u32::from_le_bytes([b[0], b[1], b[2], b[3]])
            })
            .collect();
        assert_eq!(mapped, vec![0, 1, 3, 4]);
        // Round-trip back utf16 -> scalar.
        assert_eq!(unsafe { wasm_ms_map_coords(handle, 0, 1, scratch, coords.len()) }, 0);
        let roundtrip: Vec<u32> = (0..coords.len())
            .map(|i| unsafe {
                let b = std::slice::from_raw_parts(scratch.add(i * 4), 4);
                u32::from_le_bytes([b[0], b[1], b[2], b[3]])
            })
            .collect();
        assert_eq!(roundtrip, vec![0, 1, 2, 3]);

        // Mid-surrogate in batch fails closed.
        let bad = [0u32, 2];
        for (i, c) in bad.iter().enumerate() {
            let bytes = c.to_le_bytes();
            unsafe {
                std::ptr::copy_nonoverlapping(bytes.as_ptr(), scratch.add(i * 4), 4);
            }
        }
        assert_eq!(unsafe { wasm_ms_map_coords(handle, 0, 1, scratch, bad.len()) }, 1);
        assert!(read_result_string().contains("surrogate"));

        // Direct read_slice (raw UTF-8, no JSON escaping) + u32::MAX reads to end.
        assert_eq!(wasm_ms_read_slice(handle, 0, 1, 3), 0);
        assert_eq!(read_result_string(), "🌙乙");
        assert_eq!(wasm_ms_read_slice(handle, 0, 0, u32::MAX), 0);
        assert_eq!(read_result_string(), "甲🌙乙");
        assert_eq!(wasm_ms_read_slice(handle, 0, 2, 1), 1);

        // Direct edit_utf16 using scratch buffer + null/0 deletion + flag validation.
        let rep = "🚀";
        unsafe {
            std::ptr::copy_nonoverlapping(rep.as_ptr(), scratch, rep.len());
        }
        assert_eq!(
            unsafe { wasm_ms_edit_utf16(handle, 0, 1, 3, 0, scratch, rep.len()) },
            0
        );
        let step: Value = serde_json::from_str(&read_result_string()).unwrap();
        assert_eq!(step["stats"]["source_utf16"], 4);
        assert_eq!(wasm_ms_read_slice(handle, 0, 0, u32::MAX), 0);
        assert_eq!(read_result_string(), "甲🚀乙");
        // Splitting surrogate pair fails closed.
        assert_eq!(
            unsafe { wasm_ms_edit_utf16(handle, 0, 2, 3, 0, std::ptr::null(), 0) },
            1
        );
        // Invalid flags fail closed.
        assert_eq!(
            unsafe { wasm_ms_edit_utf16(handle, 0, 0, 1, 0x8, std::ptr::null(), 0) },
            1
        );
        // Empty deletion with null/0 works.
        assert_eq!(
            unsafe { wasm_ms_edit_utf16(handle, 0, 0, 1, 0, std::ptr::null(), 0) },
            0
        );
        assert_eq!(wasm_ms_read_slice(handle, 0, 0, u32::MAX), 0);
        assert_eq!(read_result_string(), "🚀乙");

        // Freeing handle invalidates all exports.
        assert_eq!(wasm_manuscript_session_free(handle), 0);
        assert_eq!(wasm_ms_utf16_to_scalar(handle, 0, 0), u32::MAX);
        assert_eq!(wasm_ms_scalar_to_utf16(handle, 0, 0), u32::MAX);
        assert_eq!(wasm_ms_read_slice(handle, 0, 0, u32::MAX), 1);
        assert_eq!(
            unsafe { wasm_ms_map_coords(handle, 0, 0, scratch, 0) },
            1
        );
        assert_eq!(
            unsafe { wasm_ms_edit_utf16(handle, 0, 0, 0, 0, std::ptr::null(), 0) },
            1
        );
        assert_eq!(wasm_ms_state_rev(handle), -1.0);
        assert_eq!(wasm_ms_mark_saved(handle), 1);
        assert_eq!(wasm_ms_clear_saved(handle), 1);
        assert_eq!(wasm_ms_is_dirty(handle), u32::MAX);
    }

    #[test]
    fn wasm_manuscript_state_rev_and_dirty_exports_work() {
        let open =
            r#"{"op":"open","key":"11111111111111111111111111111111","source":"hello","target":"今汐"}"#;
        let handle = with_input(open, |ptr, len| unsafe {
            wasm_manuscript_session_open(ptr, len)
        });
        assert_ne!(handle, 0);

        assert_eq!(wasm_ms_state_rev(handle), 0.0);
        assert_eq!(wasm_ms_is_dirty(handle), 1);
        assert_eq!(wasm_ms_mark_saved(handle), 0);
        assert_eq!(wasm_ms_is_dirty(handle), 0);

        // Equal-length replacement advances state_rev in O(1) and marks dirty.
        let scratch = wasm_input_buf_ptr();
        unsafe {
            std::ptr::copy_nonoverlapping(b"j".as_ptr(), scratch, 1);
        }
        assert_eq!(
            unsafe { wasm_ms_edit_utf16(handle, 0, 0, 1, 0, scratch, 1) },
            0
        );
        let rev1 = wasm_ms_state_rev(handle);
        assert!(rev1 > 0.0);
        assert_eq!(wasm_ms_is_dirty(handle), 1);

        // Undo returns to saved state_rev -> clean.
        assert_eq!(
            with_input(r#"{"op":"undo"}"#, |ptr, len| unsafe {
                wasm_manuscript_session_call(handle, ptr, len)
            }),
            0
        );
        assert_eq!(wasm_ms_state_rev(handle), 0.0);
        assert_eq!(wasm_ms_is_dirty(handle), 0);

        // clear_saved drops the clean baseline.
        assert_eq!(wasm_ms_clear_saved(handle), 0);
        assert_eq!(wasm_ms_is_dirty(handle), 1);

        assert_eq!(wasm_manuscript_session_free(handle), 0);
        assert_eq!(wasm_ms_state_rev(handle), -1.0);
        assert_eq!(wasm_ms_mark_saved(handle), 1);
        assert_eq!(wasm_ms_clear_saved(handle), 1);
        assert_eq!(wasm_ms_is_dirty(handle), u32::MAX);
    }
}

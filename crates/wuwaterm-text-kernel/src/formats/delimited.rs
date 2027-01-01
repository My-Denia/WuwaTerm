//! Bounded RFC 4180 CSV / TSV state machine and lossless tabular round-trip
//! adapter.
//!
//! Records exact UTF-8 byte spans for every raw cell and 1-based physical line
//! numbers for every record. Untouched rows and untouched cells keep their raw
//! bytes, quoting, whitespace padding, and ragged column count verbatim; empty
//! cells are padded only on rows that actually receive a new translation.

use std::borrow::Cow;
use std::collections::{HashMap, HashSet};

use crate::formats::slots::{
    SlotMeta, assert_valid_raw_text, detect_eol, is_spec_blank, make_output_filename,
    reassemble_slots, split_slots, strip_bom, take_resolved_slots, trim_spec, valid_alignments,
};
use crate::formats::{
    AlignmentItemDto, AlignmentSpanDto, ColumnSelection, FormatKind, MAX_AUTO_ALIGNMENTS,
    MAX_STRUCTURED_SEGMENTS, Rfc4180RowDto, StructuredError,
};
use crate::text_spans::count_utf8_scalars;

const SOURCE_HEADERS: &[&str] = &[
    "source", "source_text", "sourcetext", "src", "original", "orig", "original_text",
    "text", "content", "string", "message", "dialogue", "line",
    "原文", "源文", "台词", "文本", "内容",
];

const TARGET_HEADERS: &[&str] = &[
    "target", "target_text", "targettext", "tgt", "translation", "translated", "translated_text",
    "trans", "localized", "localization",
    "译文", "翻译", "目标", "目标译文",
];

const ZH_HEADERS: &[&str] = &[
    "zh", "zh-cn", "zh_cn", "zh-hans", "zh_hans", "cn", "chs", "chinese", "中文", "简体中文",
];

const EN_HEADERS: &[&str] = &[
    "en", "en-us", "en_us", "en-gb", "en_gb", "eng", "english", "英文", "英语",
];

const METADATA_HEADERS: &[&str] = &[
    "id", "key", "index", "idx", "#", "no", "num", "number", "row",
    "time", "timestamp", "start", "end", "duration",
    "speaker", "character", "char", "actor", "role", "voice",
    "note", "notes", "comment", "comments", "remark", "remarks", "context", "status", "category", "type",
    "编号", "序号", "说话人", "角色", "备注", "说明", "注释", "时间戳", "分类", "状态",
];

#[derive(Debug, Clone)]
pub(crate) struct Rfc4180Cell<'a> {
    pub raw_start: usize,
    pub raw_end: usize,
    pub value: Cow<'a, str>,
}

#[derive(Debug, Clone)]
pub(crate) struct Rfc4180Row<'a> {
    pub cells: Vec<Rfc4180Cell<'a>>,
    pub row_eol: &'static str,
    pub start_line: usize,
}

#[derive(Debug, Clone)]
pub(crate) struct CsvEntry {
    pub row_index: usize,
    pub original_target_slots: Vec<String>,
    pub original_target_meta: Option<SlotMeta>,
    pub slot_meta: SlotMeta,
}

#[derive(Debug, Clone)]
pub(crate) struct ParsedDelimited<'a> {
    pub kind: FormatKind,
    pub delimiter: u8,
    pub has_bom: bool,
    pub body: Cow<'a, str>,
    pub eol: &'static str,
    pub has_trailing_newline: bool,
    pub headers: Vec<String>,
    pub rows: Vec<Rfc4180Row<'a>>,
    pub columns: ColumnSelection,
    pub appended_target_header: String,
    pub entries: Vec<CsvEntry>,
    pub source_slots: Vec<String>,
    pub initial_source: String,
    pub initial_target: String,
    pub alignments: Option<Vec<AlignmentItemDto>>,
}

impl ParsedDelimited<'_> {
    /// Carry a complete column's actual row boundaries through import. A
    /// partially filled column already supplies explicit rows with gaps.
    pub(super) fn cell_pairs(&self) -> Vec<super::CellPair> {
        if self.initial_target.is_empty() || self.alignments.is_some() {
            return vec![];
        }
        let mut source = self.source_slots.iter();
        let (mut s, mut t) = (0, 0);
        self.entries
            .iter()
            .map(|row| {
                let (start, left) = (s, t);
                for target in &row.original_target_slots {
                    // parse_delimited checked both cells' slot counts before joining.
                    s += count_utf8_scalars(source.next().unwrap().as_bytes()) + 2;
                    t += count_utf8_scalars(target.as_bytes()) + 2;
                }
                super::CellPair {
                    start,
                    end: s - 2,
                    left,
                    right: t - 2,
                }
            })
            .collect()
    }

    /// Detach from the input buffer so the parse can be cached across calls.
    pub(crate) fn into_owned(self) -> ParsedDelimited<'static> {
        ParsedDelimited {
            kind: self.kind,
            delimiter: self.delimiter,
            has_bom: self.has_bom,
            body: Cow::Owned(self.body.into_owned()),
            eol: self.eol,
            has_trailing_newline: self.has_trailing_newline,
            headers: self.headers,
            rows: self
                .rows
                .into_iter()
                .map(|row| Rfc4180Row {
                    cells: row
                        .cells
                        .into_iter()
                        .map(|cell| Rfc4180Cell {
                            raw_start: cell.raw_start,
                            raw_end: cell.raw_end,
                            value: Cow::Owned(cell.value.into_owned()),
                        })
                        .collect(),
                    row_eol: row.row_eol,
                    start_line: row.start_line,
                })
                .collect(),
            columns: self.columns,
            appended_target_header: self.appended_target_header,
            entries: self.entries,
            source_slots: self.source_slots,
            initial_source: self.initial_source,
            initial_target: self.initial_target,
            alignments: self.alignments,
        }
    }
}

#[derive(Debug, Clone)]
pub(crate) struct DelimitedExportOutput {
    pub filename: String,
    pub content: String,
    pub mime_type: &'static str,
    pub exported_count: usize,
    pub total_count: usize,
    pub untranslated_count: usize,
}

pub(crate) fn parse_delimiter_str(s: &str) -> Result<u8, StructuredError> {
    match s {
        "," => Ok(b','),
        "\t" => Ok(b'\t'),
        _ => Err(StructuredError::new("structured_invalid_request")),
    }
}

/// Bounded RFC 4180 state machine returning zero-copy cell byte spans,
/// unescaped values, row terminators, and 1-based physical starting line
/// numbers.
pub(crate) fn parse_rfc4180_rows<'a>(
    body: &'a str,
    delimiter: u8,
) -> Result<(Vec<Rfc4180Row<'a>>, bool), StructuredError> {
    let bytes = body.as_bytes();
    let len = bytes.len();
    let mut rows: Vec<Rfc4180Row<'a>> = Vec::new();
    let mut cells: Vec<Rfc4180Cell<'a>> = Vec::new();
    let mut pos = 0usize;
    let mut line = 1usize;
    let mut row_start_line = 1usize;

    while pos < len {
        if cells.is_empty() {
            row_start_line = line;
        }
        let cell_start = pos;
        let is_quoted = bytes[pos] == b'"';

        if is_quoted {
            let open_line = line;
            pos += 1;
            let inner_start = pos;
            let mut owned: Option<String> = None;
            let mut chunk_start = pos;
            let mut closed = false;

            while pos < len {
                let b = bytes[pos];
                if b == b'"' {
                    if pos + 1 < len && bytes[pos + 1] == b'"' {
                        let buf = owned.get_or_insert_with(|| String::with_capacity(pos - inner_start + 8));
                        buf.push_str(&body[chunk_start..pos]);
                        buf.push('"');
                        pos += 2;
                        chunk_start = pos;
                    } else {
                        let close_pos = pos;
                        if let Some(buf) = &mut owned {
                            buf.push_str(&body[chunk_start..close_pos]);
                        }
                        pos += 1;
                        closed = true;
                        let value = match owned {
                            Some(s) => Cow::Owned(s),
                            None => Cow::Borrowed(&body[inner_start..close_pos]),
                        };
                        cells.push(Rfc4180Cell {
                            raw_start: cell_start,
                            raw_end: pos,
                            value,
                        });
                        break;
                    }
                } else if b == b'\r' && pos + 1 < len && bytes[pos + 1] == b'\n' {
                    line += 1;
                    pos += 2;
                } else {
                    if b == b'\n' || b == b'\r' {
                        line += 1;
                    }
                    pos += 1;
                }
            }
            if !closed {
                return Err(StructuredError::with_line("structured_invalid_csv", open_line));
            }
        } else {
            while pos < len {
                let b = bytes[pos];
                if b == delimiter || b == b'\n' || b == b'\r' {
                    break;
                }
                if b == b'"' {
                    return Err(StructuredError::with_line("structured_invalid_csv", line));
                }
                pos += 1;
            }
            cells.push(Rfc4180Cell {
                raw_start: cell_start,
                raw_end: pos,
                value: Cow::Borrowed(&body[cell_start..pos]),
            });
        }

        if pos >= len {
            rows.push(Rfc4180Row {
                cells: std::mem::take(&mut cells),
                row_eol: "",
                start_line: row_start_line,
            });
            break;
        }

        let next = bytes[pos];
        if next == delimiter {
            pos += 1;
            if pos == len {
                cells.push(Rfc4180Cell {
                    raw_start: len,
                    raw_end: len,
                    value: Cow::Borrowed(""),
                });
                rows.push(Rfc4180Row {
                    cells: std::mem::take(&mut cells),
                    row_eol: "",
                    start_line: row_start_line,
                });
            }
        } else if next == b'\r' && pos + 1 < len && bytes[pos + 1] == b'\n' {
            pos += 2;
            rows.push(Rfc4180Row {
                cells: std::mem::take(&mut cells),
                row_eol: "\r\n",
                start_line: row_start_line,
            });
            line += 1;
        } else if next == b'\n' {
            pos += 1;
            rows.push(Rfc4180Row {
                cells: std::mem::take(&mut cells),
                row_eol: "\n",
                start_line: row_start_line,
            });
            line += 1;
        } else if next == b'\r' {
            pos += 1;
            rows.push(Rfc4180Row {
                cells: std::mem::take(&mut cells),
                row_eol: "\r",
                start_line: row_start_line,
            });
            line += 1;
        } else {
            return Err(StructuredError::with_line("structured_invalid_csv", line));
        }
    }

    let has_trailing_newline = rows.last().is_some_and(|r| !r.row_eol.is_empty());
    Ok((rows, has_trailing_newline))
}

#[inline]
pub(crate) fn is_blank_row(row: &Rfc4180Row<'_>) -> bool {
    row.cells.len() == 1 && row.cells[0].raw_start == row.cells[0].raw_end
}

pub(crate) fn format_csv_cell(value: &str, delimiter: u8) -> Cow<'_, str> {
    let needs_quote = value
        .as_bytes()
        .iter()
        .any(|&b| b == delimiter || matches!(b, b'"' | b'\n' | b'\r'));
    if !needs_quote {
        return Cow::Borrowed(value);
    }
    let mut out = String::with_capacity(value.len() + 4);
    out.push('"');
    for ch in value.chars() {
        if ch == '"' {
            out.push_str("\"\"");
        } else {
            out.push(ch);
        }
    }
    out.push('"');
    Cow::Owned(out)
}

pub(crate) fn format_rfc4180_rows(
    rows: &[Vec<String>],
    delimiter: u8,
    eol: &str,
    include_bom: bool,
    trailing_newline: bool,
) -> String {
    let delim_char = delimiter as char;
    let mut out = String::new();
    if include_bom {
        out.push('\u{FEFF}');
    }
    for (row_idx, row) in rows.iter().enumerate() {
        if row_idx > 0 {
            out.push_str(eol);
        }
        if row.len() == 1 && row[0].is_empty() {
            // Preserve a single empty-field record `[""]` across round-trips
            // (especially when `trailing_newline` is false) as an explicit `""`.
            out.push_str("\"\"");
            continue;
        }
        for (col_idx, cell) in row.iter().enumerate() {
            if col_idx > 0 {
                out.push(delim_char);
            }
            out.push_str(&format_csv_cell(cell, delimiter));
        }
    }
    if trailing_newline && !rows.is_empty() {
        out.push_str(eol);
    }
    out
}

pub(crate) fn to_row_dtos(rows: &[Rfc4180Row<'_>]) -> Vec<Rfc4180RowDto> {
    rows.iter()
        .map(|row| Rfc4180RowDto {
            values: row.cells.iter().map(|c| c.value.to_string()).collect(),
            start_line: row.start_line,
            row_eol: row.row_eol.to_string(),
            is_blank: is_blank_row(row),
        })
        .collect()
}

fn normalize_header_name(name: &str) -> String {
    let mut out = String::with_capacity(name.len());
    let mut in_ws = false;
    for ch in name.trim().chars() {
        if ch.is_whitespace() {
            if !in_ws {
                out.push('_');
                in_ws = true;
            }
        } else {
            in_ws = false;
            for lc in ch.to_lowercase() {
                out.push(lc);
            }
        }
    }
    out
}

fn find_header_index(normalized: &[String], candidates: &[&str], exclude: Option<usize>) -> Option<usize> {
    for &cand in candidates {
        if let Some(idx) = normalized.iter().position(|h| h == cand) {
            if Some(idx) != exclude {
                return Some(idx);
            }
        }
    }
    None
}

fn detect_columns(headers: &[String], data_rows: &[Rfc4180Row<'_>]) -> ColumnSelection {
    let normalized: Vec<String> = headers.iter().map(|h| normalize_header_name(h)).collect();
    let mut source_col = find_header_index(&normalized, SOURCE_HEADERS, None);
    let mut target_col = find_header_index(&normalized, TARGET_HEADERS, source_col);

    let zh_col = find_header_index(&normalized, ZH_HEADERS, None);
    let en_col = find_header_index(&normalized, EN_HEADERS, None);

    if source_col.is_none() {
        match (zh_col, en_col) {
            (Some(z), Some(e)) => {
                source_col = Some(z.min(e));
                if target_col.is_none() {
                    target_col = Some(z.max(e));
                }
            }
            (Some(z), None) => source_col = Some(z),
            (None, Some(e)) => source_col = Some(e),
            (None, None) => {}
        }
    } else if target_col.is_none() {
        if source_col == zh_col && en_col.is_some() {
            target_col = en_col;
        } else if source_col == en_col && zh_col.is_some() {
            target_col = zh_col;
        }
    }

    if source_col.is_none() {
        let meta_set: HashSet<&str> = METADATA_HEADERS.iter().copied().collect();
        let eligible: Vec<bool> = normalized
            .iter()
            .enumerate()
            .map(|(col, norm)| Some(col) != target_col && !meta_set.contains(norm.as_str()))
            .collect();
        let mut best_col = eligible.len();
        for row in data_rows {
            let limit = row.cells.len().min(best_col);
            for (col, cell) in row.cells[..limit].iter().enumerate() {
                if eligible[col] && !is_spec_blank(&cell.value) {
                    best_col = col;
                    break;
                }
            }
            if best_col == 0 {
                break;
            }
        }
        if best_col < eligible.len() {
            source_col = Some(best_col);
        }
    }

    let final_source = match source_col {
        Some(c) => c,
        None => {
            if target_col == Some(0) && headers.len() > 1 {
                1
            } else {
                0
            }
        }
    };
    let final_target = if target_col == Some(final_source) {
        None
    } else {
        target_col
    };

    ColumnSelection {
        source: final_source,
        target: final_target,
    }
}

fn choose_appended_target_header(headers: &[String]) -> String {
    let lower: HashSet<String> = headers.iter().map(|h| normalize_header_name(h)).collect();
    if !lower.contains("target") {
        return "target".to_string();
    }
    if !lower.contains("translation") {
        return "translation".to_string();
    }
    let mut n = 2usize;
    loop {
        let cand = format!("translation_{n}");
        if !lower.contains(&cand) {
            return cand;
        }
        n += 1;
    }
}

fn build_partial_target_alignments(
    entries: &[CsvEntry],
    source_slots: &[String],
) -> Result<(String, Vec<AlignmentItemDto>), StructuredError> {
    if entries.len() > MAX_AUTO_ALIGNMENTS
        || entries
            .iter()
            .any(|e| e.slot_meta.slot_count != 1 || e.original_target_slots.len() > 1)
    {
        return Err(StructuredError::new("structured_alignments_unrepresentable"));
    }

    let initial_source = source_slots.join("\n\n");
    let mut target_chunks: Vec<&str> = Vec::new();
    let mut built: Vec<AlignmentItemDto> = Vec::with_capacity(entries.len());
    let mut src_cursor = 0usize;
    let mut tgt_cursor = 0usize;

    for (pos, entry) in entries.iter().enumerate() {
        let slot = &source_slots[pos];
        let s_len = count_utf8_scalars(slot.as_bytes());
        let src_span = AlignmentSpanDto {
            start: src_cursor,
            end: src_cursor + s_len,
            text: slot.clone(),
        };
        src_cursor += s_len + 2;

        if let Some(t_slot) = entry.original_target_slots.first() {
            if !t_slot.is_empty() {
                let t_len = count_utf8_scalars(t_slot.as_bytes());
                if !target_chunks.is_empty() {
                    tgt_cursor += 2;
                }
                let tgt_span = AlignmentSpanDto {
                    start: tgt_cursor,
                    end: tgt_cursor + t_len,
                    text: t_slot.clone(),
                };
                tgt_cursor += t_len;
                target_chunks.push(t_slot.as_str());
                built.push(AlignmentItemDto {
                    source: src_span,
                    target: Some(tgt_span),
                });
                continue;
            }
        }
        built.push(AlignmentItemDto {
            source: src_span,
            target: None,
        });
    }

    let initial_target = target_chunks.join("\n\n");
    if !valid_alignments(&built, &initial_source, &initial_target) {
        return Err(StructuredError::new("structured_alignments_unrepresentable"));
    }
    Ok((initial_target, built))
}

pub(crate) fn parse_delimited<'a>(
    raw: &'a str,
    kind: FormatKind,
    explicit_columns: Option<ColumnSelection>,
) -> Result<ParsedDelimited<'a>, StructuredError> {
    assert_valid_raw_text(raw)?;
    let delimiter = match kind {
        FormatKind::Tsv => b'\t',
        FormatKind::Csv => b',',
        _ => return Err(StructuredError::new("structured_invalid_request")),
    };
    let (has_bom, body) = strip_bom(raw);
    let eol = detect_eol(body);
    let (rows, has_trailing_newline) = parse_rfc4180_rows(body, delimiter)?;
    if rows.len() < 2 {
        return Err(StructuredError::new("structured_no_segments"));
    }
    let headers: Vec<String> = rows[0]
        .cells
        .iter()
        .map(|c| trim_spec(&c.value).to_string())
        .collect();
    if headers.is_empty() {
        return Err(StructuredError::new("structured_invalid_csv"));
    }

    let columns = match explicit_columns {
        Some(cols) => {
            if cols.source >= headers.len() {
                return Err(StructuredError::new("structured_invalid_csv"));
            }
            if let Some(t) = cols.target {
                if t >= headers.len() || t == cols.source {
                    return Err(StructuredError::new("structured_invalid_csv"));
                }
            }
            cols
        }
        None => detect_columns(&headers, &rows[1..]),
    };

    let mut entries: Vec<CsvEntry> = Vec::new();
    let mut source_slots: Vec<String> = Vec::new();
    let mut filled_count = 0usize;

    for (row_index, row) in rows.iter().enumerate().skip(1) {
        let source_val = row
            .cells
            .get(columns.source)
            .map(|c| c.value.as_ref())
            .unwrap_or("");
        if is_spec_blank(source_val) {
            continue;
        }
        let (slots, meta) = split_slots(source_val);
        if slots.is_empty() {
            continue;
        }
        if source_slots.len() + slots.len() > MAX_STRUCTURED_SEGMENTS {
            return Err(StructuredError::new("structured_too_many_segments"));
        }
        source_slots.extend(slots);

        let existing_target = match columns.target {
            Some(tc) => row.cells.get(tc).map(|c| c.value.as_ref()).unwrap_or(""),
            None => "",
        };
        let (target_slots, target_meta) = if !is_spec_blank(existing_target) {
            filled_count += 1;
            let (ts, tm) = split_slots(existing_target);
            (ts, Some(tm))
        } else {
            (Vec::new(), None)
        };

        entries.push(CsvEntry {
            row_index,
            original_target_slots: target_slots,
            original_target_meta: target_meta,
            slot_meta: meta,
        });
    }

    if entries.is_empty() {
        return Err(StructuredError::new("structured_no_segments"));
    }

    let initial_source = source_slots.join("\n\n");
    let mut initial_target = String::new();
    let mut alignments: Option<Vec<AlignmentItemDto>> = None;

    if columns.target.is_some() {
        if filled_count == entries.len() {
            let mut joined: Vec<&str> = Vec::with_capacity(source_slots.len());
            for entry in &entries {
                if entry.original_target_slots.len() != entry.slot_meta.slot_count {
                    return Err(StructuredError::new("structured_alignments_unrepresentable"));
                }
                for slot in &entry.original_target_slots {
                    joined.push(slot.as_str());
                }
            }
            initial_target = joined.join("\n\n");
        } else if filled_count > 0 {
            let (tgt, built) = build_partial_target_alignments(&entries, &source_slots)?;
            initial_target = tgt;
            alignments = Some(built);
        }
    }

    let appended_target_header = choose_appended_target_header(&headers);

    Ok(ParsedDelimited {
        kind,
        delimiter,
        has_bom,
        body: Cow::Borrowed(body),
        eol,
        has_trailing_newline,
        headers,
        rows,
        columns,
        appended_target_header,
        entries,
        source_slots,
        initial_source,
        initial_target,
        alignments,
    })
}

pub(crate) fn validate_delimited_slots(
    parsed: &ParsedDelimited<'_>,
    resolved: &[Option<String>],
) -> Result<(usize, usize), StructuredError> {
    let mut cursor = 0usize;
    let mut translated_count = 0usize;
    let mut untranslated_count = 0usize;
    for entry in &parsed.entries {
        let taken = take_resolved_slots(resolved, cursor, entry.slot_meta.slot_count)?;
        cursor += entry.slot_meta.slot_count;
        match taken {
            None => untranslated_count += 1,
            Some(_) => translated_count += 1,
        }
    }
    Ok((translated_count, untranslated_count))
}

pub(crate) fn export_delimited(
    parsed: &ParsedDelimited<'_>,
    filename: &str,
    resolved: &[Option<String>],
) -> Result<DelimitedExportOutput, StructuredError> {
    let append_mode = parsed.columns.target.is_none();
    let mut widest = parsed.headers.len();
    for row in &parsed.rows {
        if row.cells.len() > widest {
            widest = row.cells.len();
        }
    }
    let write_col = match parsed.columns.target {
        Some(tc) => tc,
        None => widest,
    };

    let mut updated: HashMap<usize, String> = HashMap::new();
    let mut cursor = 0usize;
    let mut exported = 0usize;
    let mut untranslated = 0usize;

    for entry in &parsed.entries {
        let taken = take_resolved_slots(resolved, cursor, entry.slot_meta.slot_count)?;
        cursor += entry.slot_meta.slot_count;
        let Some(taken) = taken else {
            untranslated += 1;
            // Copying this row verbatim would bring back a cleared translation.
            // Originally blank or absent cells keep their exact representation.
            if !entry.original_target_slots.is_empty() {
                updated.insert(entry.row_index, String::new());
            }
            continue;
        };
        exported += 1;
        let same_as_original = taken.len() == entry.original_target_slots.len()
            && taken
                .iter()
                .zip(entry.original_target_slots.iter())
                .all(|(a, b)| *a == b.as_str());
        if same_as_original {
            // Unchanged target cell: preserve original raw bytes, quoting, and padding verbatim.
            continue;
        }
        let meta = match &entry.original_target_meta {
            Some(m) if m.slot_count == entry.slot_meta.slot_count => m,
            _ => &entry.slot_meta,
        };
        updated.insert(entry.row_index, reassemble_slots(&taken, meta));
    }

    let should_append = append_mode && !updated.is_empty();
    let delim_char = parsed.delimiter as char;
    let mut out = String::with_capacity(parsed.body.len() + 64);
    if parsed.has_bom {
        out.push('\u{FEFF}');
    }

    let total_rows = parsed.rows.len();
    for (row_idx, row) in parsed.rows.iter().enumerate() {
        let row_eol = if !row.row_eol.is_empty() {
            row.row_eol
        } else if row_idx + 1 < total_rows || parsed.has_trailing_newline {
            parsed.eol
        } else {
            ""
        };

        if row_idx > 0 && is_blank_row(row) {
            out.push_str(row_eol);
            continue;
        }

        if row_idx == 0 {
            for (c_idx, cell) in row.cells.iter().enumerate() {
                if c_idx > 0 {
                    out.push(delim_char);
                }
                out.push_str(&parsed.body[cell.raw_start..cell.raw_end]);
            }
            if should_append {
                let mut count = row.cells.len();
                while count < write_col {
                    out.push(delim_char);
                    count += 1;
                }
                if count > 0 {
                    out.push(delim_char);
                }
                out.push_str(&format_csv_cell(
                    &parsed.appended_target_header,
                    parsed.delimiter,
                ));
            }
            out.push_str(row_eol);
        } else if let Some(new_val) = updated.get(&row_idx) {
            let final_cols = row.cells.len().max(write_col + 1);
            for col in 0..final_cols {
                if col > 0 {
                    out.push(delim_char);
                }
                if col == write_col {
                    if new_val.is_empty()
                        && row.cells.get(col).is_some_and(|cell| {
                            parsed.body[cell.raw_start..cell.raw_end].starts_with('"')
                        })
                    {
                        out.push_str("\"\"");
                    } else {
                        out.push_str(&format_csv_cell(new_val, parsed.delimiter));
                    }
                } else if let Some(cell) = row.cells.get(col) {
                    out.push_str(&parsed.body[cell.raw_start..cell.raw_end]);
                }
            }
            out.push_str(row_eol);
        } else {
            // Untouched data row: preserve exact raw bytes without padding missing columns.
            for (c_idx, cell) in row.cells.iter().enumerate() {
                if c_idx > 0 {
                    out.push(delim_char);
                }
                out.push_str(&parsed.body[cell.raw_start..cell.raw_end]);
            }
            out.push_str(row_eol);
        }
    }

    let (ext, mime_type) = match parsed.kind {
        FormatKind::Tsv => (".tsv", "text/tab-separated-values;charset=utf-8"),
        _ => (".csv", "text/csv;charset=utf-8"),
    };

    Ok(DelimitedExportOutput {
        filename: make_output_filename(filename, ext, "-translated"),
        content: out,
        mime_type,
        exported_count: exported,
        total_count: parsed.entries.len(),
        untranslated_count: untranslated,
    })
}

//! Strict, lossless CSV / TSV adapter over csv-core.
//!
//! Records exact UTF-8 byte spans for every raw cell and 1-based physical line
//! numbers for every record. Untouched rows and untouched cells keep their raw
//! bytes, quoting, whitespace padding, and ragged column count verbatim; empty
//! cells are padded only on rows that actually receive a new translation.

use std::borrow::Cow;
use std::collections::HashSet;

use csv_core::{ReadFieldResult, ReaderBuilder, Writer, WriterBuilder};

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

// csv-core recovers malformed quoting. Reject it before accepting a field,
// distinguishing the opening line from junk on the closing line.
fn cell_value<'a>(
    raw: &'a str,
    decoded: &[u8],
    line: &mut usize,
) -> Result<Cow<'a, str>, StructuredError> {
    let invalid = |at| StructuredError::with_line("structured_invalid_csv", at);
    let Some(quoted) = raw.strip_prefix('"') else {
        if raw.contains('"') {
            return Err(invalid(*line));
        }
        return Ok(Cow::Borrowed(raw));
    };
    // The first quote left after skipping doubled pairs must end the cell.
    let Some((_, tail)) = quoted.split("\"\"").find_map(|part| part.split_once('"')) else {
        return Err(invalid(*line));
    };
    *line += raw.matches(['\r', '\n']).count() - raw.matches("\r\n").count();
    if !tail.is_empty() {
        return Err(invalid(*line));
    }
    let inner = &quoted[..quoted.len() - 1];
    if inner.len() == decoded.len() {
        Ok(Cow::Borrowed(inner))
    } else {
        let value = std::str::from_utf8(decoded).map_err(|_| invalid(*line))?;
        Ok(Cow::Owned(value.to_owned()))
    }
}

pub(crate) fn parse_rfc4180_rows(
    body: &str,
    delimiter: u8,
) -> Result<(Vec<Rfc4180Row<'_>>, bool), StructuredError> {
    if body.is_empty() {
        return Ok((Vec::new(), false));
    }
    const INITIAL_SCRATCH_CAP: usize = 4096;
    let mut reader = ReaderBuilder::new().delimiter(delimiter).build();
    // Start with a 4 KiB scratch buffer (or smaller for tiny inputs) and
    // double on `OutputFull`, avoiding whole-file scratch allocation while
    // still keeping escaped-value decoding single-pass.
    let mut scratch = vec![0u8; body.len().saturating_add(1).min(INITIAL_SCRATCH_CAP)];
    let mut rows = Vec::new();
    let mut pos = 0;
    let mut line = 1;

    while pos < body.len() {
        let start_line = line;
        let mut cells = Vec::new();
        // Start in a field, not at file/record start: csv-core would otherwise
        // strip a caller-retained BOM and skip empty physical records.
        reader.read_field(&[delimiter], &mut [0]);
        let row_eol = loop {
            let raw_start = pos;
            let mut total_written = 0usize;
            let result = loop {
                let (res, consumed, written) =
                    reader.read_field(&body.as_bytes()[pos..], &mut scratch[total_written..]);
                pos += consumed;
                total_written += written;
                match res {
                    ReadFieldResult::OutputFull => {
                        let next_len = scratch
                            .len()
                            .saturating_mul(2)
                            .max(total_written.saturating_add(1))
                            .max(INITIAL_SCRATCH_CAP);
                        scratch.resize(next_len, 0);
                    }
                    other => break other,
                }
            };
            let total_consumed = pos - raw_start;
            // A terminated field includes its delimiter or the first EOL byte.
            // At EOF the final field can also be empty after a delimiter.
            let raw_end = match result {
                ReadFieldResult::Field { .. } if total_consumed > 0 => pos - 1,
                ReadFieldResult::InputEmpty | ReadFieldResult::Field { .. } => pos,
                _ => return Err(StructuredError::with_line("structured_invalid_csv", line)),
            };
            let value =
                cell_value(&body[raw_start..raw_end], &scratch[..total_written], &mut line)?;
            cells.push(Rfc4180Cell {
                raw_start,
                raw_end,
                value,
            });
            match body.as_bytes().get(raw_end) {
                Some(b'\r') if body.as_bytes().get(pos) == Some(&b'\n') => {
                    pos += 1;
                    break "\r\n";
                }
                Some(b'\r') => break "\r",
                Some(b'\n') => break "\n",
                None => break "",
                _ => continue,
            }
        };
        rows.push(Rfc4180Row {
            cells,
            row_eol,
            start_line,
        });
        line += 1;
    }

    Ok((rows, body.ends_with(['\r', '\n'])))
}

#[inline]
pub(crate) fn is_blank_row(row: &Rfc4180Row<'_>) -> bool {
    row.cells.len() == 1 && row.cells[0].raw_start == row.cells[0].raw_end
}

fn push_cell(out: &mut String, writer: &mut Writer, value: &str) {
    if !writer.should_quote(value.as_bytes()) {
        out.push_str(value);
        return;
    }
    // At most two bytes per input byte, plus the enclosing quotes.
    let mut buf = vec![0; 2 * value.len() + 2];
    let (_, _, written) = writer.field(value.as_bytes(), &mut buf);
    let (_, end) = writer.finish(&mut buf[written..]);
    out.push_str(std::str::from_utf8(&buf[..written + end]).expect("CSV quoting preserves UTF-8"));
}

pub(crate) fn format_rfc4180_rows(
    rows: &[Vec<String>],
    delimiter: u8,
    eol: &str,
    include_bom: bool,
    trailing_newline: bool,
) -> String {
    let mut writer = WriterBuilder::new().delimiter(delimiter).build();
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
                out.push(delimiter as char);
            }
            push_cell(&mut out, &mut writer, cell);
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
    let (rows, _) = parse_rfc4180_rows(body, delimiter)?;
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
    let mut updated = Vec::new();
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
                updated.push((entry.row_index, String::new()));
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
        updated.push((entry.row_index, reassemble_slots(&taken, meta)));
    }

    let write_col = parsed.columns.target.unwrap_or_else(|| {
        parsed.rows.iter().map(|r| r.cells.len()).max().unwrap_or(0)
    });
    let mut writer = WriterBuilder::new().delimiter(parsed.delimiter).build();
    let mut out = String::with_capacity(parsed.body.len() + 64);
    if parsed.has_bom {
        out.push('\u{FEFF}');
    }

    // Entries are in document order. Splice only edited targets, copying
    // intervening rows, delimiters and mixed EOLs directly from the original.
    let header = (parsed.columns.target.is_none() && !updated.is_empty())
        .then_some((0, parsed.appended_target_header.as_str()));
    let mut pos = 0;
    let changes = updated.iter().map(|(i, s)| (*i, s.as_str()));
    for (index, value) in header.into_iter().chain(changes) {
        let cells = &parsed.rows[index].cells;
        if let Some(cell) = cells.get(write_col) {
            out.push_str(&parsed.body[pos..cell.raw_start]);
            pos = cell.raw_end;
            if value.is_empty() && parsed.body[cell.raw_start..pos].starts_with('"') {
                out.push_str("\"\"");
                continue;
            }
        } else {
            let end = cells.last().expect("every CSV row has a field").raw_end;
            out.push_str(&parsed.body[pos..end]);
            pos = end;
            for _ in cells.len()..=write_col {
                out.push(parsed.delimiter as char);
            }
        }
        push_cell(&mut out, &mut writer, value);
    }
    out.push_str(&parsed.body[pos..]);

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

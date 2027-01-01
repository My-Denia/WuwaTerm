use super::format_segment_pairs;
use pyo3::{exceptions::PyValueError, prelude::*, types::PyDict};
use wuwaterm_text_kernel::manuscript::{
    DeliveryHints, Direction, Edit, Focus, ManuscriptInfo, ManuscriptSession as Session, Origin,
    Side, Span, Step, UnitStats,
};

macro_rules! fields {
    ($out:ident,$object:expr,$($name:ident),*)=>{$($out.set_item(stringify!($name),$object.$name)?;)*}
}

fn info_dict<'py>(py: Python<'py>, info: &ManuscriptInfo) -> PyResult<Bound<'py, PyDict>> {
    let out = hints(py, &info.delivery)?;
    out.set_item("id", info.id.as_ref())?;
    fields!(
        out, info, count, segmented, inferred, linked, pending, resumable
    );
    Ok(out)
}

fn stats_dict<'py>(py: Python<'py>, stats: UnitStats) -> PyResult<Bound<'py, PyDict>> {
    let out = PyDict::new(py);
    fields!(
        out,
        stats,
        total,
        linked,
        unlinked,
        trusted,
        stale,
        protected,
        confirmed,
        machine,
        hand,
        memory,
        imported,
        pending,
        ready,
        omitted,
        doubt,
        orphans,
        inferred,
        segmented,
        source_chars,
        target_chars,
        source_non_ws_chars,
        target_non_ws_chars
    );
    Ok(out)
}
fn parse_side(s: &str) -> PyResult<Side> {
    match s {
        "source" => Ok(Side::Source),
        "target" => Ok(Side::Target),
        _ => Err(PyValueError::new_err("expected source or target")),
    }
}

fn step(py: Python<'_>, result: Result<Step, String>) -> PyResult<Bound<'_, PyDict>> {
    let s = result.map_err(PyValueError::new_err)?;
    let out = PyDict::new(py);
    let delta = PyDict::new(py);
    fields!(
        delta,
        s.delta,
        unit_count,
        changed_units,
        structural_change,
        inserted_count
    );
    if let Some(span) = s.delta.removed_range {
        delta.set_item("removed_range", span)?;
    }
    if let Some(r) = s.review {
        let review = PyDict::new(py);
        fields!(
            review,
            r,
            window_count,
            changed_windows,
            window_structural_change
        );
        out.set_item("review", review)?;
    }
    out.set_item("step_id", s.step_id)?;
    out.set_item("info", info_dict(py, &s.info)?)?;
    out.set_item("stats", stats_dict(py, s.stats)?)?;
    out.set_item("delta", delta)?;
    out.set_item(
        "splices",
        s.splices
            .into_iter()
            .map(|e| {
                (
                    if e.side == Side::Source {
                        "source"
                    } else {
                        "target"
                    },
                    e.start,
                    e.end,
                    e.text,
                )
            })
            .collect::<Vec<_>>(),
    )?;
    Ok(out)
}

fn hints<'py>(py: Python<'py>, delivery: &DeliveryHints) -> PyResult<Bound<'py, PyDict>> {
    let out = PyDict::new(py);
    for (name, item) in [
        ("unchanged", &delivery.unchanged),
        ("repeated", &delivery.repeated),
    ] {
        if let Some(item) = item {
            let row = PyDict::new(py);
            row.set_item("index", item.index)?;
            row.set_item("id", item.id.as_ref())?;
            fields!(row, item, source, target);
            if let Some(focus) = item.focus {
                row.set_item("focus", focus)?;
            }
            out.set_item(name, row)?;
        }
    }
    Ok(out)
}

#[pyclass]
pub(super) struct ManuscriptSession(Session);

#[pymethods]
impl ManuscriptSession {
    #[new]
    fn new(key: &str, source: &str, target: &str) -> PyResult<Self> {
        Session::open(key, source, target)
            .map(Self)
            .map_err(PyValueError::new_err)
    }
    #[staticmethod]
    fn open_json(input: &str) -> PyResult<Self> {
        Session::open_json(input)
            .map(Self)
            .map_err(PyValueError::new_err)
    }
    #[staticmethod]
    fn from_v8_state(key: &str, source: &str, target: &str, state: &str) -> PyResult<Self> {
        Session::from_v8_state(key, source, target, state)
            .map(Self)
            .map_err(PyValueError::new_err)
    }
    #[getter]
    fn step_id(&self) -> u64 {
        self.0.step_id()
    }

    #[pyo3(signature=(side,start,end,text,coalesce=false))]
    fn edit_text<'py>(
        &mut self,
        py: Python<'py>,
        side: &str,
        start: usize,
        end: usize,
        text: String,
        coalesce: bool,
    ) -> PyResult<Bound<'py, PyDict>> {
        step(
            py,
            self.0
                .edit(Edit::text(parse_side(side)?, start, end, text), coalesce),
        )
    }
    fn edit_batch<'py>(
        &mut self,
        py: Python<'py>,
        edits: Vec<(String, usize, usize, String)>,
    ) -> PyResult<Bound<'py, PyDict>> {
        let edits = edits
            .into_iter()
            .map(|(s, a, b, t)| Ok(Edit::text(parse_side(&s)?, a, b, t)))
            .collect::<PyResult<Vec<_>>>()?;
        step(py, self.0.edit_batch(edits, false))
    }
    fn reading(&self, side: &str, at: usize) -> PyResult<Option<[Span; 2]>> {
        Ok(self.0.reading(parse_side(side)?, at))
    }
    #[pyo3(signature=(side,at))]
    fn focus<'py>(
        &self,
        py: Python<'py>,
        side: Option<&str>,
        at: usize,
    ) -> PyResult<Option<Bound<'py, PyDict>>> {
        let Some(focus) = self.0.focus(side.map(parse_side).transpose()?, at) else {
            return Ok(None);
        };
        let out = PyDict::new(py);
        match focus {
            Focus::Loose { loose } => out.set_item("loose", loose)?,
            Focus::Unit {
                index,
                anchor,
                row,
                prev,
                next,
            } => {
                out.set_item("index", index)?;
                out.set_item("anchor", anchor)?;
                out.set_item("prev", prev)?;
                out.set_item("next", next)?;
                let r = PyDict::new(py);
                r.set_item("id", row.id.as_ref())?;
                fields!(r, row, source, target, trusted, protected, automatic);
                r.set_item("receipt", row.receipt.as_deref())?;
                r.set_item("previous", row.previous.as_deref())?;
                r.set_item("fillable", row.fillable)?;
                r.set_item(
                    "origin",
                    match row.origin {
                        Origin::Pending => "pending",
                        Origin::Ready => "ready",
                        Origin::Machine => "machine",
                        Origin::Hand => "hand",
                        Origin::Memory => "memory",
                        Origin::Imported => "imported",
                        Origin::Omitted => "omitted",
                        Origin::Doubt => "doubt",
                    },
                )?;
                r.set_item(
                    "confirmed",
                    row.confirmed.map(|d| match d {
                        Direction::ToEnglish => "zh-en",
                        Direction::ToChinese => "en-zh",
                    }),
                )?;
                out.set_item("row", r)?;
            }
        }
        Ok(Some(out))
    }
    fn info<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        info_dict(py, self.0.info())
    }
    fn delivery_check<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        hints(py, self.0.delivery_check())
    }

    fn overview<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        let overview = self.0.overview();
        let out = PyDict::new(py);
        let mut notices = Vec::with_capacity(overview.notices.len());
        for notice in &overview.notices {
            let row = PyDict::new(py);
            fields!(row, notice, kind, first, last);
            notices.push(row);
        }
        out.set_item("notices", notices)?;
        fields!(
            out, overview, unresolved, omitted, proposed, insert, replace
        );
        Ok(out)
    }

    fn unit_stats<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        stats_dict(py, self.0.unit_stats())
    }
    fn begin_group(&mut self) -> PyResult<()> {
        self.0.begin_group().map_err(PyValueError::new_err)
    }
    fn end_group(&mut self) -> PyResult<()> {
        self.0.end_group().map_err(PyValueError::new_err)
    }
    fn fork(&self) -> Self {
        Self(self.0.fork())
    }
    fn redo_to<'py>(&mut self, py: Python<'py>, step_id: u64) -> PyResult<Bound<'py, PyDict>> {
        step(py, self.0.redo_to(step_id))
    }
    fn step_unit<'py>(
        &self,
        py: Python<'py>,
        side: &str,
        at: usize,
        delta: isize,
    ) -> PyResult<Option<Bound<'py, PyDict>>> {
        let Some(pos) = self.0.step_unit(parse_side(side)?, at, delta) else {
            return Ok(None);
        };
        let out = PyDict::new(py);
        fields!(
            out,
            pos,
            index,
            count,
            source_start,
            source_end,
            target_start,
            target_end
        );
        Ok(Some(out))
    }
    #[pyo3(signature=(start,end,limit=1800,merge=true))]
    fn review_slice<'py>(
        &mut self,
        py: Python<'py>,
        start: usize,
        end: usize,
        limit: usize,
        merge: bool,
    ) -> PyResult<Bound<'py, PyDict>> {
        let view = self
            .0
            .review_range(limit, merge, start, end)
            .map_err(PyValueError::new_err)?;
        let out = PyDict::new(py);
        fields!(out, view, from, to, total);
        out.set_item("pairs", format_segment_pairs(view.pairs))?;
        fields!(out, view, windows, version, reasons);
        out.set_item("proportionalCuts", view.cuts)?;
        Ok(out)
    }
    fn review_hashes(&mut self, start: usize, end: usize) -> PyResult<Vec<[String; 2]>> {
        self.0
            .review_hashes(start, end)
            .map_err(PyValueError::new_err)
    }
    fn review_keys(&mut self) -> PyResult<Vec<Option<String>>> {
        self.0.review_keys().map_err(PyValueError::new_err)
    }
    fn review_keys_for_ranges(&self, ranges: Vec<[Span; 2]>) -> Vec<Option<String>> {
        self.0.review_keys_for_ranges(&ranges)
    }
    fn undo<'py>(&mut self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        step(py, self.0.undo())
    }
    fn redo<'py>(&mut self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        step(py, self.0.redo())
    }
    fn undo_to<'py>(&mut self, py: Python<'py>, step_id: u64) -> PyResult<Bound<'py, PyDict>> {
        step(py, self.0.undo_to(step_id))
    }
    fn split_unit<'py>(
        &mut self,
        py: Python<'py>,
        source: Span,
        target: Span,
    ) -> PyResult<Bound<'py, PyDict>> {
        step(py, self.0.split_unit(source, target))
    }
    fn merge_units<'py>(
        &mut self,
        py: Python<'py>,
        source: Span,
        target: Span,
    ) -> PyResult<Bound<'py, PyDict>> {
        step(py, self.0.merge_units(source, target))
    }
    fn transfer<'py>(
        &mut self,
        py: Python<'py>,
        side: &str,
        span: Span,
        at: usize,
        text: String,
        token: String,
    ) -> PyResult<Bound<'py, PyDict>> {
        step(
            py,
            self.0.transfer(parse_side(side)?, span, at, text, token),
        )
    }
    fn save_state_json(&self, draft: bool) -> PyResult<String> {
        self.0.save_state_json(draft).map_err(PyValueError::new_err)
    }
    #[pyo3(signature=(split=false))]
    fn plan_json(&self, split: bool) -> PyResult<String> {
        self.0.plan(split).map_err(PyValueError::new_err)
    }
    fn land_json(&mut self, request: &str) -> PyResult<String> {
        self.0.land_json(request).map_err(PyValueError::new_err)
    }
    fn request_json(&mut self, request: &str) -> PyResult<String> {
        self.0.request_json(request).map_err(PyValueError::new_err)
    }
}

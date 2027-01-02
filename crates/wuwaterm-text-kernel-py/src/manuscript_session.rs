use super::format_segment_pairs;
use pyo3::{exceptions::PyValueError, prelude::*, types::PyDict};
use pythonize::pythonize;
use wuwaterm_text_kernel::manuscript::{Edit, ManuscriptSession as Session, Side, Span, Step};

fn parse_side(s: &str) -> PyResult<Side> {
    match s {
        "source" => Ok(Side::Source),
        "target" => Ok(Side::Target),
        _ => Err(PyValueError::new_err("expected source or target")),
    }
}

fn step(py: Python<'_>, result: Result<Step, String>) -> PyResult<Bound<'_, PyAny>> {
    let mut s = result.map_err(PyValueError::new_err)?;
    // The Python editor consumes splice tuples. All other fields share
    // the kernel's Serde contract, with no intermediate JSON string.
    let splices = std::mem::take(&mut s.splices);
    let out = pythonize(py, &s)?;
    let tuples: Vec<_> = splices
        .into_iter()
        .map(|e| {
            let side = match e.side {
                Side::Source => "source",
                Side::Target => "target",
            };
            (side, e.start, e.end, e.text)
        })
        .collect();
    out.set_item("splices", tuples)?;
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
    fn state_rev(&self) -> u64 {
        self.0.state_rev()
    }
    fn mark_saved(&mut self) {
        self.0.mark_saved();
    }
    fn clear_saved(&mut self) {
        self.0.clear_saved();
    }
    fn is_dirty(&self) -> bool {
        self.0.is_dirty()
    }
    fn state_digest(&self) -> String {
        self.0.state_digest().to_string()
    }
    fn text_len(&self, side: &str) -> PyResult<usize> {
        Ok(self.0.text_len(parse_side(side)?))
    }
    fn text_len_utf16(&self, side: &str) -> PyResult<usize> {
        Ok(self.0.text_len_utf16(parse_side(side)?))
    }
    fn read_text(&self, side: &str) -> PyResult<String> {
        Ok(self.0.read_text(parse_side(side)?))
    }
    #[pyo3(signature=(side, start=0, end=None))]
    fn read_slice(&self, side: &str, start: usize, end: Option<usize>) -> PyResult<String> {
        let side = parse_side(side)?;
        let end = end.unwrap_or_else(|| self.0.text_len(side));
        self.0
            .read_slice(side, start, end)
            .map_err(PyValueError::new_err)
    }
    fn utf16_to_scalar(&self, side: &str, utf16: usize) -> PyResult<usize> {
        self.0
            .utf16_to_scalar(parse_side(side)?, utf16)
            .map_err(PyValueError::new_err)
    }
    fn scalar_to_utf16(&self, side: &str, scalar: usize) -> PyResult<usize> {
        self.0
            .scalar_to_utf16(parse_side(side)?, scalar)
            .map_err(PyValueError::new_err)
    }
    #[pyo3(signature=(side, from_u16, to_u16, text, coalesce=false))]
    fn edit_utf16<'py>(
        &mut self,
        py: Python<'py>,
        side: &str,
        from_u16: usize,
        to_u16: usize,
        text: String,
        coalesce: bool,
    ) -> PyResult<Bound<'py, PyAny>> {
        step(
            py,
            self.0
                .edit_utf16(parse_side(side)?, from_u16, to_u16, text, coalesce),
        )
    }

    #[pyo3(signature=(side, from_u16, to_u16, text, coalesce=false, pasted=false, inferred=false))]
    fn edit_utf16_with_flags<'py>(
        &mut self,
        py: Python<'py>,
        side: &str,
        from_u16: usize,
        to_u16: usize,
        text: String,
        coalesce: bool,
        pasted: bool,
        inferred: bool,
    ) -> PyResult<Bound<'py, PyAny>> {
        step(
            py,
            self.0.edit_utf16_with_flags(
                parse_side(side)?,
                from_u16,
                to_u16,
                text,
                coalesce,
                pasted,
                inferred,
            ),
        )
    }

    #[pyo3(signature=(edits, coalesce=false))]
    fn edit_batch_utf16<'py>(
        &mut self,
        py: Python<'py>,
        edits: Vec<(String, usize, usize, String)>,
        coalesce: bool,
    ) -> PyResult<Bound<'py, PyAny>> {
        let edits = edits
            .into_iter()
            .map(|(s, a, b, t)| Ok(Edit::text(parse_side(&s)?, a, b, t)))
            .collect::<PyResult<Vec<_>>>()?;
        step(py, self.0.edit_batch_utf16(edits, coalesce))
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
    ) -> PyResult<Bound<'py, PyAny>> {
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
    ) -> PyResult<Bound<'py, PyAny>> {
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
    ) -> PyResult<Bound<'py, PyAny>> {
        Ok(pythonize(
            py,
            &self.0.focus(side.map(parse_side).transpose()?, at),
        )?)
    }
    fn info<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        Ok(pythonize(py, self.0.info())?)
    }
    fn delivery_check<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        Ok(pythonize(py, self.0.delivery_check())?)
    }
    fn overview<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        Ok(pythonize(py, self.0.overview())?)
    }
    fn unit_stats<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        Ok(pythonize(py, &self.0.unit_stats())?)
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
    fn redo_to<'py>(&mut self, py: Python<'py>, step_id: u64) -> PyResult<Bound<'py, PyAny>> {
        step(py, self.0.redo_to(step_id))
    }
    fn step_unit<'py>(
        &self,
        py: Python<'py>,
        side: &str,
        at: usize,
        delta: isize,
    ) -> PyResult<Bound<'py, PyAny>> {
        Ok(pythonize(
            py,
            &self.0.step_unit(parse_side(side)?, at, delta),
        )?)
    }
    #[pyo3(signature=(start,end,limit=1800,merge=true))]
    fn review_slice<'py>(
        &mut self,
        py: Python<'py>,
        start: usize,
        end: usize,
        limit: usize,
        merge: bool,
    ) -> PyResult<Bound<'py, PyAny>> {
        let view = self
            .0
            .review_range(limit, merge, start, end)
            .map_err(PyValueError::new_err)?;
        let out = PyDict::new(py);
        out.set_item("from", view.from)?;
        out.set_item("to", view.to)?;
        out.set_item("total", view.total)?;
        out.set_item("pairs", format_segment_pairs(view.pairs))?;
        out.set_item("windows", view.windows)?;
        out.set_item("version", view.version)?;
        out.set_item("reasons", view.reasons)?;
        out.set_item("proportionalCuts", view.cuts)?;
        Ok(out.into_any())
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
    fn mark_step<'py>(&mut self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        step(py, Ok(self.0.mark_step()))
    }
    fn undo<'py>(&mut self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        step(py, self.0.undo())
    }
    fn redo<'py>(&mut self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        step(py, self.0.redo())
    }
    fn undo_to<'py>(&mut self, py: Python<'py>, step_id: u64) -> PyResult<Bound<'py, PyAny>> {
        step(py, self.0.undo_to(step_id))
    }
    fn split_unit<'py>(
        &mut self,
        py: Python<'py>,
        source: Span,
        target: Span,
    ) -> PyResult<Bound<'py, PyAny>> {
        step(py, self.0.split_unit(source, target))
    }
    fn merge_units<'py>(
        &mut self,
        py: Python<'py>,
        source: Span,
        target: Span,
    ) -> PyResult<Bound<'py, PyAny>> {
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
    ) -> PyResult<Bound<'py, PyAny>> {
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

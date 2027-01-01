//! The CPython extension: `_native` is `mml._native`, the PyO3 tier over the
//! mml-rs engine. Parse semantics stay in the engine; this crate only names
//! the module the wheel imports.

use pyo3::prelude::*;

#[pymodule]
fn _native(module: &Bound<'_, PyModule>) -> PyResult<()> {
    mml_rs::python::init(module)
}

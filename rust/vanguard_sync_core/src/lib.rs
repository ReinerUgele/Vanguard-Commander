// SPDX-License-Identifier: GPL-3.0-or-later
// Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
//! Sync-Kern des Vanguard Commander in Rust.
//!
//! Enthält, was über Richtig oder Falsch eines Abgleichs entscheidet: Ausnahmen (Muster und Erkennung nach
//! Inhalt), die Auflistung der PC-Seite, SHA-256 und die Entscheidung je Datei mit allen Schutzregeln.
//! Was nur Daten bewegt (SSH, Daemon, Papierkorb, Protokoll), bleibt in Python.
//!
//! Gleiche Ergebnisse wie die Python-Fassung – das prüfen die Vergleichstests (tests/test_sync_core.py).
//! Ohne Python-Anbindung (`--no-default-features`) als normale Rust-Bibliothek nutzbar, z. B. für Nemeton.

pub mod decide;
pub mod local;
pub mod pattern;
pub mod rules;

/// Schnittstellen-Version: Die Python-Seite nutzt den Kern nur, wenn sie dazu passt.
pub const ABI: u32 = 2;

#[cfg(feature = "python")]
mod py {
    use std::collections::{HashMap, HashSet};
    use std::path::PathBuf;

    use pyo3::prelude::*;

    use crate::decide::{self as dec, Base, Config, Input, Stat};
    use crate::local;
    use crate::pattern;
    use crate::rules::{self, Marker};

    #[pyclass(frozen)]
    struct Matcher(pattern::Matcher);

    #[pymethods]
    impl Matcher {
        #[new]
        fn new(patterns: Vec<String>) -> Self {
            Matcher(pattern::Matcher::new(&patterns))
        }
        #[pyo3(signature = (rel, is_dir=false))]
        fn is_match(&self, rel: &str, is_dir: bool) -> bool {
            self.0.is_match(rel, is_dir)
        }
    }

    /// Muster + Marker. markers: [(dir_contains, dir_named, sibling, label)]
    #[pyclass(frozen)]
    struct Rules(rules::Rules);

    #[pymethods]
    impl Rules {
        #[new]
        fn new(patterns: Vec<String>, markers: Vec<(String, String, String, String)>) -> Self {
            let ms = markers
                .into_iter()
                .map(|(dir_contains, dir_named, sibling, label)| Marker { dir_contains, dir_named, sibling, label })
                .collect();
            Rules(rules::Rules::new(&patterns, ms))
        }
        #[pyo3(signature = (rel, is_dir=false))]
        fn excluded(&self, rel: &str, is_dir: bool) -> bool {
            self.0.excluded(rel, is_dir)
        }
        fn marker_dirs(&self, py: Python<'_>, rels: Vec<String>) -> Vec<(String, String)> {
            let r = &self.0;
            py.allow_threads(|| r.marker_dirs(&rels))
        }
        fn keep(&self, py: Python<'_>, rels: Vec<String>) -> Vec<bool> {
            let r = &self.0;
            py.allow_threads(|| r.keep(&rels))
        }
    }

    /// PC-Ordner auflisten: ([(rel, Größe, Zeit)], [geöffnete Datenbanken], [nicht lesbar])
    #[pyfunction]
    #[allow(clippy::type_complexity)]
    fn list_local(py: Python<'_>, root: PathBuf, rules: &Rules) -> (Vec<(String, i64, f64)>, Vec<String>, Vec<String>) {
        let r = &rules.0;
        let out = py.allow_threads(|| local::list_local(&root, r));
        (out.files, out.busy, out.unreadable)
    }

    #[pyfunction]
    fn sha256_files(py: Python<'_>, root: PathBuf, rels: Vec<String>) -> HashMap<String, String> {
        py.allow_threads(|| local::sha256_files(&root, &rels).into_iter().collect())
    }

    #[pyfunction]
    fn sha256_paths(py: Python<'_>, paths: Vec<String>) -> HashMap<String, String> {
        py.allow_threads(|| local::sha256_paths(&paths).into_iter().collect())
    }

    #[pyfunction]
    fn states(rels: Vec<String>, cur: HashMap<String, Stat>, base: HashMap<String, Base>, side_l: bool)
              -> HashMap<String, String> {
        rels.iter().map(|r| (r.clone(), dec::state(r, &cur, &base, side_l).to_string())).collect()
    }

    #[pyfunction]
    fn windows_name_problem(rel: &str) -> String {
        dec::windows_name_problem(rel)
    }

    type PyAction = (String, String, String, String, bool, String, String);

    #[pyfunction]
    #[pyo3(signature = (rels, l, r, base, ls, rs, lsha, rsha, direction, propagate_deletes, conflict,
                        resend_missing, initial, decisions, excl_del, busy, case_insensitive, windows_names))]
    #[allow(clippy::too_many_arguments, clippy::type_complexity)]
    fn decide(
        py: Python<'_>,
        rels: Vec<String>,
        l: HashMap<String, Stat>,
        r: HashMap<String, Stat>,
        base: HashMap<String, Base>,
        ls: HashMap<String, String>,
        rs: HashMap<String, String>,
        lsha: HashMap<String, String>,
        rsha: HashMap<String, String>,
        direction: String,
        propagate_deletes: bool,
        conflict: String,
        resend_missing: bool,
        initial: String,
        decisions: HashMap<String, (String, String, String)>,
        excl_del: HashMap<String, String>,
        busy: HashSet<String>,
        case_insensitive: bool,
        windows_names: bool,
    ) -> (Vec<PyAction>, HashMap<String, String>, HashMap<String, String>) {
        let out = py.allow_threads(|| {
            dec::decide(Input {
                rels: &rels,
                l: &l,
                r: &r,
                base: &base,
                ls,
                rs,
                lsha,
                rsha,
                cfg: Config { direction, propagate_deletes, conflict, resend_missing },
                initial,
                decisions,
                excl_del,
                busy,
                case_insensitive,
                windows_names,
            })
        });
        let acts = out
            .actions
            .into_iter()
            .map(|a| (a.op, a.rel, a.sha, a.sha2, a.overwrite, a.note, a.keep))
            .collect();
        (acts, out.lsha, out.rsha)
    }

    #[pymodule]
    fn vanguard_sync_core(m: &Bound<'_, PyModule>) -> PyResult<()> {
        m.add("__version__", env!("CARGO_PKG_VERSION"))?;
        m.add("ABI", crate::ABI)?;
        m.add_class::<Matcher>()?;
        m.add_class::<Rules>()?;
        m.add_function(wrap_pyfunction!(list_local, m)?)?;
        m.add_function(wrap_pyfunction!(sha256_files, m)?)?;
        m.add_function(wrap_pyfunction!(sha256_paths, m)?)?;
        m.add_function(wrap_pyfunction!(states, m)?)?;
        m.add_function(wrap_pyfunction!(decide, m)?)?;
        m.add_function(wrap_pyfunction!(windows_name_problem, m)?)?;
        Ok(())
    }
}

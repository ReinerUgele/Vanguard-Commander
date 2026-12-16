// SPDX-License-Identifier: GPL-3.0-or-later
// Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
//! Regeln eines Paars: Muster plus Erkennung nach Inhalt (Marker) – wie `excludes.Rules` in Python.

use std::collections::{HashMap, HashSet};

use crate::pattern::Matcher;

/// Erkennung nach Inhalt: Ordner, in dem `dir_contains` liegt – oder Ordner `dir_named`, neben dem `sibling` liegt.
#[derive(Clone, Debug, Default)]
pub struct Marker {
    pub dir_contains: String,
    pub dir_named: String,
    pub sibling: String,
    pub label: String,
}

pub struct Rules {
    pub matcher: Matcher,
    pub markers: Vec<Marker>,
}

impl Rules {
    pub fn new<S: AsRef<str>>(patterns: &[S], markers: Vec<Marker>) -> Rules {
        Rules { matcher: Matcher::new(patterns), markers }
    }

    pub fn excluded(&self, rel: &str, is_dir: bool) -> bool {
        self.matcher.is_match(rel, is_dir)
    }

    /// Ist der Ordner `name` nach seinem Inhalt auszuschließen? Rückgabe: Bezeichnung oder "".
    pub fn marker_for<C, P>(&self, name: &str, contains: C, parent_has: P) -> String
    where
        C: Fn(&str) -> bool,
        P: Fn(&str) -> bool,
    {
        let low = name.to_lowercase();
        for m in &self.markers {
            if !m.dir_contains.is_empty() && contains(&m.dir_contains) {
                return m.label.clone();
            }
            if !m.dir_named.is_empty()
                && low == m.dir_named.to_lowercase()
                && (m.sibling.is_empty() || parent_has(&m.sibling))
            {
                return m.label.clone();
            }
        }
        String::new()
    }

    /// Aus einer vollständigen Dateiliste: Ordner, die nach Inhalt ausgeschlossen sind (Pfad → Bezeichnung).
    /// Reihenfolge und Schreibweise wie in Python (erste Schreibweise eines Ordners gilt).
    pub fn marker_dirs(&self, rels: &[String]) -> Vec<(String, String)> {
        if self.markers.is_empty() {
            return vec![];
        }
        // files: klein → Original (letzte gewinnt), in Reihenfolge des ersten Auftretens
        let mut order: Vec<String> = vec![];
        let mut files: HashMap<String, String> = HashMap::new();
        for r in rels {
            let low = r.to_lowercase();
            if !files.contains_key(&low) {
                order.push(low.clone());
            }
            files.insert(low, r.clone());
        }
        let mut dir_order: Vec<String> = vec![];
        let mut dirs: HashMap<String, String> = HashMap::new();
        for low in &order {
            let orig = &files[low];
            let parts: Vec<&str> = orig.split('/').collect();
            for i in 1..parts.len() {
                let d = parts[..i].join("/");
                let ld = d.to_lowercase();
                if let std::collections::hash_map::Entry::Vacant(e) = dirs.entry(ld.clone()) {
                    dir_order.push(ld);
                    e.insert(d);
                }
            }
        }
        let mut out = vec![];
        for low_dir in &dir_order {
            let d = &dirs[low_dir];
            let parent = match low_dir.rfind('/') {
                Some(p) => &low_dir[..p],
                None => "",
            };
            let base = match d.rfind('/') {
                Some(p) => &d[p + 1..],
                None => d.as_str(),
            };
            let label = self.marker_for(
                base,
                |x| files.contains_key(&format!("{}/{}", low_dir, x.to_lowercase())),
                |x| {
                    let k = if parent.is_empty() {
                        x.to_lowercase()
                    } else {
                        format!("{}/{}", parent, x.to_lowercase())
                    };
                    files.contains_key(&k)
                },
            );
            if !label.is_empty() {
                out.push((d.clone(), label));
            }
        }
        out
    }

    /// Welche Einträge bleiben? (Muster und Erkennung nach Inhalt aus derselben Liste)
    pub fn keep(&self, rels: &[String]) -> Vec<bool> {
        let marked: HashSet<String> = self.marker_dirs(rels).into_iter().map(|(d, _)| d.to_lowercase()).collect();
        rels.iter()
            .map(|rel| {
                if self.excluded(rel, false) {
                    return false;
                }
                if !marked.is_empty() {
                    let low = rel.to_lowercase();
                    let parts: Vec<&str> = low.split('/').collect();
                    for i in 1..parts.len() {
                        if marked.contains(&parts[..i].join("/")) {
                            return false;
                        }
                    }
                }
                true
            })
            .collect()
    }
}

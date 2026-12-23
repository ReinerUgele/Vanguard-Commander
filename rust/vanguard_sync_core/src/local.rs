// SPDX-License-Identifier: GPL-3.0-or-later
// Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
//! PC-Seite: Ordner auflisten (mit Ausnahmen und Erkennung nach Inhalt) und SHA-256 berechnen.
//! Verhalten wie `LocalSide.list` / `LocalSide.sha` in Python. Lange Pfade unter Windows erledigt die
//! Rust-Standardbibliothek selbst.

use std::collections::HashSet;
use std::fs;
use std::io::Read;
use std::path::{Path, PathBuf};
use std::time::UNIX_EPOCH;

use rayon::prelude::*;
use sha2::{Digest, Sha256};

use crate::rules::Rules;

const BUSY_SUFFIXES: [&str; 3] = ["-wal", "-shm", "-journal"];

/// 'Vault/x.db-wal' → 'Vault/x.db' (die Datenbank ist gerade geöffnet).
pub fn busy_of(rel: &str) -> Option<String> {
    for suf in BUSY_SUFFIXES {
        if rel.ends_with(suf) && rel.len() > suf.len() {
            return Some(rel[..rel.len() - suf.len()].to_string());
        }
    }
    None
}

/// Zeit wie Pythons `st_mtime` (Sekunden + Nanosekunden · 1e-9, als f64) – damit beide Kerne denselben Wert sehen.
pub fn mtime_of(md: &fs::Metadata) -> f64 {
    match md.modified() {
        Ok(t) => match t.duration_since(UNIX_EPOCH) {
            Ok(d) => d.as_secs() as f64 + d.subsec_nanos() as f64 * 1e-9,
            Err(e) => {
                let d = e.duration();
                -(d.as_secs() as f64 + d.subsec_nanos() as f64 * 1e-9)
            }
        },
        Err(_) => 0.0,
    }
}

pub fn abs_path(root: &Path, rel: &str) -> PathBuf {
    let mut p = root.to_path_buf();
    for part in rel.split('/') {
        p.push(part);
    }
    p
}

pub struct Listing {
    pub files: Vec<(String, i64, f64)>,
    pub busy: Vec<String>,
    /// Ordner/Dateien, die sich nicht lesen ließen ("" = der Startordner selbst). Fehlen sie in `files`, heißt das
    /// NICHT, dass sie gelöscht wurden.
    pub unreadable: Vec<String>,
}

/// Wie os.walk: oben beginnen, Verknüpfungen nicht folgen, unlesbare Unterordner still auslassen.
pub fn list_local(root: &Path, rules: &Rules) -> Listing {
    let mut files = vec![];
    let mut unreadable: Vec<String> = vec![];
    let gone = |e: &std::io::Error| e.kind() == std::io::ErrorKind::NotFound;
    let mut busy: HashSet<String> = HashSet::new();
    let mut stack: Vec<(PathBuf, String)> = vec![(root.to_path_buf(), String::new())];
    while let Some((dir, rel_dir)) = stack.pop() {
        let entries = match fs::read_dir(&dir) {
            Ok(e) => e,
            Err(e) => {
                if rel_dir.is_empty() || !gone(&e) {
                    unreadable.push(rel_dir.clone());
                }
                continue;
            }
        };
        let mut dirs: Vec<(String, PathBuf, bool)> = vec![]; // name, Pfad, Verknüpfung?
        let mut names: Vec<(String, PathBuf)> = vec![];
        for entry in entries {
            let entry = match entry {
                Ok(e) => e,
                Err(_) => {
                    unreadable.push(rel_dir.clone()); // Auflistung unvollständig
                    break;
                }
            };
            let name = match entry.file_name().into_string() {
                Ok(n) => n,
                Err(_) => continue, // Name nicht als Unicode darstellbar – Python würde ihn auch nicht sauber führen
            };
            let path = entry.path();
            let ft = match entry.file_type() {
                Ok(f) => f,
                Err(e) => {
                    if !gone(&e) {
                        unreadable.push(if rel_dir.is_empty() { name } else { format!("{}/{}", rel_dir, name) });
                    }
                    continue;
                }
            };
            // os.walk: is_dir() folgt Verknüpfungen – eine Verknüpfung auf einen Ordner zählt als Ordner
            let is_dir = if ft.is_symlink() { fs::metadata(&path).map(|m| m.is_dir()).unwrap_or(false) } else { ft.is_dir() };
            if is_dir {
                dirs.push((name, path, ft.is_symlink()));
            } else {
                names.push((name, path));
            }
        }
        let low_files: HashSet<String> = names.iter().map(|(n, _)| n.to_lowercase()).collect();
        let mut keep_dirs = vec![];
        for (d, path, is_link) in dirs {
            let rd = if rel_dir.is_empty() { d.clone() } else { format!("{}/{}", rel_dir, d) };
            if is_link || rules.excluded(&rd, true) {
                continue;
            }
            if !rules.markers.is_empty() {
                let label = rules.marker_for(&d, |x| path.join(x).exists(), |x| low_files.contains(&x.to_lowercase()));
                if !label.is_empty() {
                    continue; // nach Inhalt erkannt: Python-Umgebung, Cache-Ordner …
                }
            }
            keep_dirs.push((path, rd));
        }
        for (f, path) in names {
            let rel = if rel_dir.is_empty() { f.clone() } else { format!("{}/{}", rel_dir, f) };
            if let Some(db) = busy_of(&rel) {
                busy.insert(db);
            }
            if rules.excluded(&rel, false) {
                continue;
            }
            let md = match fs::symlink_metadata(&path) {
                Ok(m) => m,
                Err(e) => {
                    if !gone(&e) {
                        unreadable.push(rel);
                    }
                    continue;
                }
            };
            if !md.file_type().is_file() {
                continue; // Verknüpfungen und Sonderdateien nie
            }
            files.push((rel, md.len() as i64, mtime_of(&md)));
        }
        // Reihenfolge wie os.walk (von oben nach unten); für das Ergebnis egal, nur für Lesbarkeit
        for item in keep_dirs.into_iter().rev() {
            stack.push(item);
        }
    }
    let mut busy: Vec<String> = busy.into_iter().collect();
    busy.sort();
    unreadable.sort();
    unreadable.dedup();
    Listing { files, busy, unreadable }
}

fn sha_file(path: &Path) -> Option<String> {
    // nur gewöhnliche Dateien – keine Verknüpfung, kein FIFO (Öffnen würde dort hängen)
    if !fs::symlink_metadata(path).ok()?.file_type().is_file() {
        return None;
    }
    let mut f = fs::File::open(path).ok()?;
    if !f.metadata().ok()?.is_file() {
        return None;
    }
    let mut h = Sha256::new();
    let mut buf = vec![0u8; 1 << 20];
    loop {
        let n = f.read(&mut buf).ok()?;
        if n == 0 {
            break;
        }
        h.update(&buf[..n]);
    }
    Some(h.finalize().iter().map(|b| format!("{:02x}", b)).collect())
}

/// Höchstens so viele Dateien gleichzeitig: schnell auf SSDs, ohne eine Festplatte (HDD) zum Springen zu zwingen.
pub const SHA_THREADS: usize = 4;

fn pool() -> Option<rayon::ThreadPool> {
    rayon::ThreadPoolBuilder::new().num_threads(SHA_THREADS).build().ok()
}

/// SHA-256 vieler Dateien parallel. Nicht lesbare Dateien fehlen im Ergebnis (wie in Python).
pub fn sha256_files(root: &Path, rels: &[String]) -> Vec<(String, String)> {
    let work = || {
        rels.par_iter()
            .filter_map(|rel| sha_file(&abs_path(root, rel)).map(|s| (rel.clone(), s)))
            .collect()
    };
    match pool() {
        Some(p) => p.install(work),
        None => rels.iter().filter_map(|rel| sha_file(&abs_path(root, rel)).map(|s| (rel.clone(), s))).collect(),
    }
}

pub fn sha256_paths(paths: &[String]) -> Vec<(String, String)> {
    let work = || paths.par_iter().filter_map(|p| sha_file(Path::new(p)).map(|s| (p.clone(), s))).collect();
    match pool() {
        Some(p) => p.install(work),
        None => paths.iter().filter_map(|p| sha_file(Path::new(p)).map(|s| (p.clone(), s))).collect(),
    }
}

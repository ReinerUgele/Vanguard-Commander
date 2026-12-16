// SPDX-License-Identifier: GPL-3.0-or-later
// Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
//! Mustervergleich wie `excludes._Matcher` in Python (gleiche Regeln, gleiche Ergebnisse).
//!
//! * `name` / `*.tmp`  – Datei oder Ordner dieses Namens, überall
//! * `name/`           – Ordner dieses Namens, überall
//! * `/name/`, `a/b/`  – genau dieser Ordner ab der Wurzel
//! * `Vault/*.db`      – Pfad ab der Wurzel; trifft das Muster einen Ordner, gilt es für alles darin
//! * `**/a/b/`         – Ordner a/b in beliebiger Tiefe
//!
//! Groß-/Kleinschreibung egal. `*` passt (wie Pythons fnmatch) auch über `/` hinweg.

use regex::Regex;

/// Übersetzt ein fnmatch-Muster in einen regulären Ausdruck (ohne Anker) – wie `fnmatch.translate`.
pub fn translate(pat: &str) -> String {
    let chars: Vec<char> = pat.chars().collect();
    let n = chars.len();
    let mut out = String::new();
    let mut last_star = false;
    let mut i = 0;
    while i < n {
        let c = chars[i];
        i += 1;
        match c {
            '*' => {
                if !last_star {
                    out.push_str(".*");
                }
                last_star = true;
                continue;
            }
            '?' => out.push('.'),
            '[' => {
                let mut j = i;
                if j < n && chars[j] == '!' {
                    j += 1;
                }
                if j < n && chars[j] == ']' {
                    j += 1;
                }
                while j < n && chars[j] != ']' {
                    j += 1;
                }
                if j >= n {
                    out.push_str("\\[");
                } else {
                    let stuff: Vec<char> = chars[i..j].to_vec();
                    i = j + 1;
                    if stuff.is_empty() {
                        out.push_str("(?!)"); // nie
                    } else if stuff == ['!'] {
                        out.push('.');
                    } else {
                        let mut set = String::from("[");
                        let mut k = 0;
                        if stuff[0] == '!' {
                            set.push('^');
                            k = 1;
                        } else if stuff[0] == '^' {
                            set.push_str("\\^");
                            k = 1;
                        }
                        for &ch in &stuff[k..] {
                            match ch {
                                '\\' | '[' | ']' | '&' | '~' | '|' => {
                                    set.push('\\');
                                    set.push(ch);
                                }
                                _ => set.push(ch),
                            }
                        }
                        set.push(']');
                        out.push_str(&set);
                    }
                }
            }
            _ => out.push_str(&regex::escape(&c.to_string())),
        }
        last_star = false;
    }
    out
}

fn combine(pats: &[String]) -> Option<Regex> {
    if pats.is_empty() {
        return None;
    }
    let body: Vec<String> = pats.iter().map(|p| format!("(?:{})", translate(p))).collect();
    // „(?s)“: Punkt passt auf alles; ungültige Muster (sehr selten) passen auf nichts
    Regex::new(&format!("(?s)^(?:{})$", body.join("|")))
        .ok()
        .or_else(|| {
            let ok: Vec<String> = pats
                .iter()
                .filter(|p| Regex::new(&format!("(?s)^(?:{})$", translate(p))).is_ok())
                .map(|p| format!("(?:{})", translate(p)))
                .collect();
            if ok.is_empty() {
                None
            } else {
                Regex::new(&format!("(?s)^(?:{})$", ok.join("|"))).ok()
            }
        })
}

/// Viele Muster auf einmal, je Art ein zusammengesetzter Ausdruck.
pub struct Matcher {
    names: Option<Regex>,
    dirnames: Option<Regex>,
    anch: Option<Regex>,
    anch_dir: Option<Regex>,
    any_path: Option<Regex>,
    any_dir: Option<Regex>,
}

const HOLE: &str = "\u{0}"; // Platzhalter: „etwas in diesem Ordner“

impl Matcher {
    pub fn new<S: AsRef<str>>(patterns: &[S]) -> Matcher {
        let (mut names, mut dirnames, mut anch, mut anch_dir, mut any_path, mut any_dir) =
            (vec![], vec![], vec![], vec![], vec![], vec![]);
        for raw in patterns {
            let pat = raw.as_ref().trim().replace('\\', "/").to_lowercase();
            if pat.is_empty() || pat.starts_with('#') {
                continue;
            }
            let is_dir = pat.ends_with('/');
            let mut body: &str = pat.trim_end_matches('/');
            let anywhere = body.starts_with("**/");
            if anywhere {
                body = &body[3..];
            }
            let anchored = body.starts_with('/');
            let body = body.trim_matches('/').to_string();
            if body.is_empty() {
                continue;
            }
            if anywhere {
                if is_dir { any_dir.push(body) } else { any_path.push(body) }
            } else if anchored || body.contains('/') {
                if is_dir { anch_dir.push(body) } else { anch.push(body) }
            } else if is_dir {
                dirnames.push(body)
            } else {
                names.push(body)
            }
        }
        Matcher {
            names: combine(&names),
            dirnames: combine(&dirnames),
            anch: combine(&anch),
            anch_dir: combine(&anch_dir),
            any_path: combine(&any_path),
            any_dir: combine(&any_dir),
        }
    }

    pub fn is_match(&self, rel: &str, is_dir: bool) -> bool {
        let low = rel.to_lowercase();
        let mut parts: Vec<&str> = low.trim_matches('/').split('/').collect();
        if is_dir {
            parts.push(HOLE);
        }
        let n = parts.len();
        if let Some(rx) = &self.names {
            let upto = if is_dir { n - 1 } else { n };
            if parts[..upto].iter().any(|p| rx.is_match(p)) {
                return true;
            }
        }
        if let Some(rx) = &self.dirnames {
            if parts[..n - 1].iter().any(|p| rx.is_match(p)) {
                return true;
            }
        }
        if self.anch.is_some() || self.anch_dir.is_some() {
            for i in 1..=n {
                let pre = parts[..i].join("/");
                if i < n {
                    if let Some(rx) = &self.anch_dir {
                        if rx.is_match(&pre) {
                            return true;
                        }
                    }
                }
                if let Some(rx) = &self.anch {
                    if (i < n || !is_dir) && rx.is_match(&pre) {
                        return true;
                    }
                }
            }
        }
        if self.any_path.is_some() || self.any_dir.is_some() {
            for s in 0..n {
                for e in (s + 1)..=n {
                    let seg = parts[s..e].join("/");
                    if e < n {
                        if let Some(rx) = &self.any_dir {
                            if rx.is_match(&seg) {
                                return true;
                            }
                        }
                    }
                    if let Some(rx) = &self.any_path {
                        if (e < n || !is_dir) && rx.is_match(&seg) {
                            return true;
                        }
                    }
                }
            }
        }
        false
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn m(p: &[&str]) -> Matcher {
        Matcher::new(p)
    }

    #[test]
    fn basics() {
        let x = m(&["*.tmp", "node_modules/", "/Vault/", "Vault/*.db", "**/.yarn/cache/", ".env"]);
        assert!(x.is_match("a/b.TMP", false));
        assert!(x.is_match("web/node_modules/x.js", false));
        assert!(!x.is_match("node_modules", false));
        assert!(x.is_match("node_modules", true));
        assert!(x.is_match("Vault/luna.db", false));
        assert!(!x.is_match("sub/Vault/x.md", false));
        assert!(x.is_match("p/.yarn/cache/z", false));
        assert!(!x.is_match(".yarn/releases/y.js", false));
        assert!(x.is_match("cfg/.env", false));
        assert!(!x.is_match("environment/x.md", false));
    }

    #[test]
    fn brackets() {
        let x = m(&["[Bb]in/", "x[!0-9].txt", "a[.txt"]);
        assert!(x.is_match("bin/a", false));
        assert!(x.is_match("Bin/a", false));
        assert!(x.is_match("xa.txt", false));
        assert!(!x.is_match("x1.txt", false));
        assert!(x.is_match("a[.txt", false));
    }
}

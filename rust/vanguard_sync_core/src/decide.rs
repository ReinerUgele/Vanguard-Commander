// SPDX-License-Identifier: GPL-3.0-or-later
// Copyright (C) 2026 The Vanguard Commander Authors (siehe AUTHORS)
//! Die Entscheidung je Datei – Drei-Wege-Vergleich gegen den letzten gemeinsamen Stand (Basis).
//! Genau wie `SyncEngine._decide/_one_way/_initial/_conflict` und die Schutzregeln in `plan()` (Python).
//! Jede Seite wird nur mit ihrer eigenen Uhr verglichen; ob sich der Inhalt geändert hat, entscheidet SHA-256.

use std::collections::{HashMap, HashSet};

pub const ABSENT: &str = "fehlt";
pub const SAME: &str = "gleich";
pub const CHANGED: &str = "geändert";
pub const NEW: &str = "neu";
pub const CHECK: &str = "prüfen";

pub type Stat = (i64, f64);
/// Basis: (Größe PC, Zeit PC, Größe Server, Zeit Server, sha)
pub type Base = (i64, f64, i64, f64, String);

#[derive(Clone, Debug, PartialEq)]
pub struct Action {
    pub op: String,
    pub rel: String,
    pub sha: String,
    pub sha2: String,
    pub overwrite: bool,
    pub note: String,
    pub keep: String,
}

impl Action {
    fn new(op: &str, rel: &str) -> Action {
        Action { op: op.into(), rel: rel.into(), sha: String::new(), sha2: String::new(), overwrite: false,
                 note: String::new(), keep: String::new() }
    }
    fn sha(mut self, s: &str) -> Action {
        self.sha = s.into();
        self
    }
    fn sha2(mut self, s: &str) -> Action {
        self.sha2 = s.into();
        self
    }
    fn over(mut self, o: bool) -> Action {
        self.overwrite = o;
        self
    }
    fn note(mut self, n: &str) -> Action {
        self.note = n.into();
        self
    }
    fn keep(mut self, k: &str) -> Action {
        self.keep = k.into();
        self
    }
}

pub struct Config {
    pub direction: String,
    pub propagate_deletes: bool,
    pub conflict: String,
    pub resend_missing: bool,
}

/// Zustand einer Seite vor dem Rechnen der Prüfsummen.
pub fn state(rel: &str, cur: &HashMap<String, Stat>, base: &HashMap<String, Base>, side_l: bool) -> &'static str {
    let Some(&(size, mtime)) = cur.get(rel) else { return ABSENT };
    let Some(b) = base.get(rel) else { return NEW };
    let (bs, bm) = if side_l { (b.0, b.1) } else { (b.2, b.3) };
    if size == bs && (mtime - bm).abs() < 1.0 { SAME } else { CHECK }
}

const WIN_BAD: [char; 8] = ['<', '>', ':', '"', '|', '?', '*', '\\'];

fn py_repr(c: char) -> String {
    match c {
        '\\' => "'\\\\'".into(),
        '\'' => "\"'\"".into(),
        '\t' => "'\\t'".into(),
        '\n' => "'\\n'".into(),
        '\r' => "'\\r'".into(),
        c if (c as u32) < 32 => format!("'\\x{:02x}'", c as u32),
        c => format!("'{}'", c),
    }
}

/// Name, den Windows nicht erlaubt? Rückgabe: Grund oder "" (wie `windows_name_problem`).
pub fn windows_name_problem(rel: &str) -> String {
    for part in rel.split('/') {
        let mut bad: Vec<char> = part.chars().filter(|c| WIN_BAD.contains(c) || (*c as u32) < 32).collect();
        bad.sort();
        bad.dedup();
        if !bad.is_empty() {
            return format!("Zeichen {}", bad.iter().map(|c| py_repr(*c)).collect::<Vec<_>>().join(" "));
        }
        if part.ends_with('.') || part.ends_with(' ') {
            return "endet mit Punkt oder Leerzeichen".into();
        }
        let stem = part.split('.').next().unwrap_or("");
        let up = stem.to_uppercase();
        let reserved = ["CON", "PRN", "AUX", "NUL"].contains(&up.as_str())
            || ((up.starts_with("COM") || up.starts_with("LPT"))
                && up.len() == 4
                && ('1'..='9').contains(&up.chars().nth(3).unwrap()));
        if reserved {
            return format!("reservierter Name {}", stem);
        }
    }
    String::new()
}

pub struct Input<'a> {
    pub rels: &'a [String],
    pub l: &'a HashMap<String, Stat>,
    pub r: &'a HashMap<String, Stat>,
    pub base: &'a HashMap<String, Base>,
    pub ls: HashMap<String, String>,
    pub rs: HashMap<String, String>,
    pub lsha: HashMap<String, String>,
    pub rsha: HashMap<String, String>,
    pub cfg: Config,
    pub initial: String,
    pub decisions: HashMap<String, (String, String, String)>, // rel → (win, l_sha, r_sha)
    pub excl_del: HashMap<String, String>,
    pub busy: HashSet<String>,
    pub case_insensitive: bool,
    pub windows_names: bool,
}

pub struct Output {
    pub actions: Vec<Action>,
    pub lsha: HashMap<String, String>,
    pub rsha: HashMap<String, String>,
}

fn get<'a>(m: &'a HashMap<String, String>, k: &str) -> &'a str {
    m.get(k).map(|s| s.as_str()).unwrap_or("")
}

struct Ctx<'a> {
    cfg: &'a Config,
    decisions: &'a HashMap<String, (String, String, String)>,
}

impl<'a> Ctx<'a> {
    fn initial(&self, r: &str, orig: &str, inp: &Input, lsha: &HashMap<String, String>, rsha: &HashMap<String, String>) -> Vec<Action> {
        let (ls, rs) = (get(lsha, r), get(rsha, r));
        if orig == "remote" {
            if inp.r.contains_key(r) {
                if inp.l.contains_key(r) && !ls.is_empty() && ls == rs {
                    return vec![Action::new("record", r).sha(rs)];
                }
                return vec![Action::new("down", r).sha(rs).over(inp.l.contains_key(r)).note("Server ist das Original")];
            }
            return vec![Action::new("del_l", r).note("nur auf dem PC – Server ist das Original")];
        }
        if inp.l.contains_key(r) {
            if inp.r.contains_key(r) && !ls.is_empty() && ls == rs {
                return vec![Action::new("record", r).sha(ls)];
            }
            return vec![Action::new("up", r).sha(ls).over(inp.r.contains_key(r)).note("PC ist das Original")];
        }
        vec![Action::new("del_r", r).note("nur auf dem Server – PC ist das Original")]
    }

    fn conflict(&self, r: &str, why: &str, lsha: &HashMap<String, String>, rsha: &HashMap<String, String>) -> Vec<Action> {
        let (ls, rs) = (get(lsha, r), get(rsha, r));
        let mut mode: String =
            if ["remote", "local", "ask"].contains(&self.cfg.conflict.as_str()) { self.cfg.conflict.clone() } else { "copy".into() };
        let mut how = "Einstellung";
        if mode == "ask" {
            match self.decisions.get(r) {
                Some((win, dl, dr)) if dl == ls && dr == rs => {
                    mode = if win.is_empty() { "copy".into() } else { win.clone() };
                    how = "deine Entscheidung";
                }
                _ => return vec![Action::new("ask", r).sha(rs).sha2(ls).note(why)],
            }
        }
        if mode == "remote" {
            return vec![Action::new("down", r).sha(rs).over(true).keep("l").note(&format!(
                "Konflikt ({why}) – Server-Fassung gewinnt ({how}), PC-Fassung im Sync-Papierkorb"))];
        }
        if mode == "local" {
            return vec![Action::new("up", r).sha(ls).over(true).keep("r").note(&format!(
                "Konflikt ({why}) – PC-Fassung gewinnt ({how}), Server-Fassung im Sync-Papierkorb"))];
        }
        vec![Action::new("conflict", r).sha(rs).sha2(ls).note(why)]
    }

    #[allow(clippy::too_many_arguments)]
    fn one_way(&self, r: &str, src: &str, dst: &str, b: Option<&Base>, ssha: &HashMap<String, String>,
               dsha: &HashMap<String, String>) -> Vec<Action> {
        let bsha = b.map(|x| x.4.as_str()).unwrap_or("");
        let s_or_b = ssha.get(r).map(|s| s.as_str()).unwrap_or(bsha);
        if src == ABSENT && dst == ABSENT {
            return vec![Action::new("drop", r)];
        }
        if src == ABSENT {
            if dst == SAME && b.is_some() && self.cfg.propagate_deletes {
                return vec![Action::new("del_r", r)];
            }
            return if b.is_some() { vec![Action::new("drop", r)] } else { vec![] };
        }
        let source_wins = self.cfg.conflict == "source";
        if dst == ABSENT {
            if b.is_some() && src == SAME && !self.cfg.resend_missing {
                return vec![]; // Eingang: Ziel hat die Datei abgeholt – nicht erneut schicken
            }
            return vec![Action::new("up", r).sha(s_or_b)];
        }
        if src == NEW || src == CHANGED || b.is_none() {
            let (s, d) = (get(ssha, r), get(dsha, r));
            if !s.is_empty() && s == d {
                return vec![Action::new("record", r).sha(s)];
            }
            if (dst == SAME && b.is_some()) || source_wins {
                return vec![Action::new("up", r).sha(s).over(true).note(if dst != SAME { "Quelle gewinnt" } else { "" })];
            }
            return vec![Action::new("conflict_r", r).sha(s).sha2(d).note("Ziel hat eine eigene Fassung")];
        }
        if dst == CHANGED {
            if source_wins {
                return vec![Action::new("up", r).sha(s_or_b).over(true).note("am Ziel geändert – Quelle gewinnt")];
            }
            return vec![Action::new("skip", r).note("nur auf dem Ziel geändert – wird bei „nur hin“ nicht zurückübertragen")];
        }
        vec![]
    }

    #[allow(clippy::too_many_arguments)]
    fn decide(&self, r: &str, l: &str, rr: &str, b: Option<&Base>, inp: &Input, lsha: &HashMap<String, String>,
              rsha: &HashMap<String, String>) -> Vec<Action> {
        let d = self.cfg.direction.as_str();
        if d == "down" {
            let mut acts = self.one_way(r, rr, l, b, rsha, lsha);
            for a in acts.iter_mut() {
                a.op = match a.op.as_str() {
                    "up" => "down".into(),
                    "del_r" => "del_l".into(),
                    "conflict_r" => "conflict_l".into(),
                    o => o.into(),
                };
            }
            return acts;
        }
        if d == "up" {
            return self.one_way(r, l, rr, b, lsha, rsha);
        }
        let (ls, rs) = (get(lsha, r), get(rsha, r));
        if l == ABSENT && rr == ABSENT {
            return vec![Action::new("drop", r)];
        }
        let Some(b) = b else {
            if l == NEW && rr == ABSENT {
                return vec![Action::new("up", r).sha(ls)];
            }
            if l == ABSENT && rr == NEW {
                return vec![Action::new("down", r).sha(rs)];
            }
            if !ls.is_empty() && ls == rs {
                return vec![Action::new("record", r).sha(ls)];
            }
            return self.conflict(r, "auf beiden Seiten neu, verschieden", lsha, rsha);
        };
        if l == SAME && rr == SAME {
            let lt = inp.l.get(r).map(|x| *x != (b.0, b.1)).unwrap_or(false);
            let rt = inp.r.get(r).map(|x| *x != (b.2, b.3)).unwrap_or(false);
            return if lt || rt { vec![Action::new("touch", r).sha(&b.4)] } else { vec![] };
        }
        if l == CHANGED && rr == SAME {
            return vec![Action::new("up", r).sha(ls).over(true)];
        }
        if l == SAME && rr == CHANGED {
            return vec![Action::new("down", r).sha(rs).over(true)];
        }
        if l == CHANGED && rr == CHANGED {
            if lsha.get(r) == rsha.get(r) {
                return vec![Action::new("record", r).sha(ls)];
            }
            return self.conflict(r, "auf beiden Seiten geändert", lsha, rsha);
        }
        let rs_or_b = rsha.get(r).map(|s| s.as_str()).unwrap_or(&b.4);
        let ls_or_b = lsha.get(r).map(|s| s.as_str()).unwrap_or(&b.4);
        if l == ABSENT && rr == SAME {
            if self.cfg.propagate_deletes {
                return vec![Action::new("del_r", r)];
            }
            return vec![Action::new("down", r).sha(rs_or_b).note("lokal gelöscht – wiederhergestellt")];
        }
        if l == ABSENT && rr == CHANGED {
            return vec![Action::new("down", r).sha(rs).note("lokal gelöscht, auf dem Server geändert – bleibt erhalten")];
        }
        if l == SAME && rr == ABSENT {
            if self.cfg.propagate_deletes {
                return vec![Action::new("del_l", r)];
            }
            return vec![Action::new("up", r).sha(ls_or_b).note("auf dem Server gelöscht – wiederhergestellt")];
        }
        if l == CHANGED && rr == ABSENT {
            return vec![Action::new("up", r).sha(ls).note("auf dem Server gelöscht, lokal geändert – bleibt erhalten")];
        }
        vec![Action::new("skip", r).note(&format!("unklarer Zustand {l}/{rr}"))]
    }
}

/// Zustände auflösen, entscheiden und die Schutzregeln anwenden.
pub fn decide(mut inp: Input) -> Output {
    let mut lsha = std::mem::take(&mut inp.lsha);
    let mut rsha = std::mem::take(&mut inp.rsha);
    let mut ls = std::mem::take(&mut inp.ls);
    let mut rs = std::mem::take(&mut inp.rs);
    // „prüfen“ auflösen: nur Zeit geändert, Inhalt gleich → „gleich“
    for r in inp.rels {
        let b = inp.base.get(r);
        if ls.get(r).map(|s| s == CHECK).unwrap_or(false) {
            let same = b.map(|b| lsha.get(r) == Some(&b.4)).unwrap_or(false);
            ls.insert(r.clone(), if same { SAME } else { CHANGED }.into());
        }
        if rs.get(r).map(|s| s == CHECK).unwrap_or(false) {
            let same = b.map(|b| rsha.get(r) == Some(&b.4)).unwrap_or(false);
            rs.insert(r.clone(), if same { SAME } else { CHANGED }.into());
        }
        if let Some(b) = b {
            if ls.get(r).map(|s| s == SAME).unwrap_or(false) {
                lsha.entry(r.clone()).or_insert_with(|| b.4.clone());
            }
            if rs.get(r).map(|s| s == SAME).unwrap_or(false) {
                rsha.entry(r.clone()).or_insert_with(|| b.4.clone());
            }
        }
    }
    let ctx = Ctx { cfg: &inp.cfg, decisions: &inp.decisions };
    let mut acts: Vec<Action> = vec![];
    for r in inp.rels {
        if let Some(op) = inp.excl_del.get(r) {
            acts.push(Action::new(op, r).note("jetzt ausgeschlossen – am Ziel in den Sync-Papierkorb"));
        } else if !inp.initial.is_empty() && !inp.base.contains_key(r) {
            acts.extend(ctx.initial(r, &inp.initial, &inp, &lsha, &rsha));
        } else {
            let l = ls.get(r).map(|s| s.as_str()).unwrap_or(ABSENT);
            let rr = rs.get(r).map(|s| s.as_str()).unwrap_or(ABSENT);
            acts.extend(ctx.decide(r, l, rr, inp.base.get(r), &inp, &lsha, &rsha));
        }
    }
    // Datei konnte nicht gelesen werden → ohne Prüfsumme nichts tun
    for a in acts.iter_mut() {
        let needs_two = ["conflict", "conflict_r", "conflict_l", "ask"].contains(&a.op.as_str());
        let needs_one = ["up", "down", "record", "touch"].contains(&a.op.as_str());
        if (needs_one && a.sha.is_empty()) || (needs_two && (a.sha.is_empty() || a.sha2.is_empty())) {
            *a = Action::new("skip", &a.rel).note("Datei konnte nicht gelesen werden (gesperrt, keine Rechte oder gerade \
                                                   gelöscht) – nächster Versuch beim nächsten Abgleich");
        }
    }
    // Namen, die es auf diesem PC nicht geben kann
    if inp.case_insensitive || inp.windows_names {
        let mut by_lower: HashMap<String, usize> = HashMap::new();
        for r in inp.rels {
            *by_lower.entry(r.to_lowercase()).or_default() += 1;
        }
        for a in acts.iter_mut() {
            let mut why = String::new();
            if inp.case_insensitive && by_lower.get(&a.rel.to_lowercase()).copied().unwrap_or(0) > 1 {
                why = "Namen unterscheiden sich nur in Groß-/Kleinschreibung – auf diesem PC nicht möglich".into();
            } else if inp.windows_names && ["down", "conflict", "conflict_l"].contains(&a.op.as_str()) {
                let p = windows_name_problem(&a.rel);
                if !p.is_empty() {
                    why = format!("Dateiname auf Windows nicht erlaubt ({p})");
                }
            }
            if !why.is_empty() && a.op != "skip" && a.op != "drop" {
                *a = Action::new("skip", &a.rel).note(&why);
            }
        }
    }
    // Geöffnete Datenbanken nie anfassen
    for a in acts.iter_mut() {
        if inp.busy.contains(&a.rel) && !["record", "touch", "drop", "skip"].contains(&a.op.as_str()) {
            *a = Action::new("skip", &a.rel)
                .note("Datenbank ist gerade geöffnet (-wal/-shm/-journal) – wird abgeglichen, sobald sie geschlossen ist");
        }
    }
    Output { actions: acts, lsha, rsha }
}

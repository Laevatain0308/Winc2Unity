use crate::protocol::Range;
use std::collections::{BTreeMap, HashMap, HashSet};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TriBool {
    True,
    False,
    Unknown,
}

impl TriBool {
    fn not(self) -> Self {
        match self {
            TriBool::True => TriBool::False,
            TriBool::False => TriBool::True,
            TriBool::Unknown => TriBool::Unknown,
        }
    }

    fn and(self, rhs: Self) -> Self {
        match (self, rhs) {
            (TriBool::False, _) | (_, TriBool::False) => TriBool::False,
            (TriBool::True, TriBool::True) => TriBool::True,
            _ => TriBool::Unknown,
        }
    }

    fn or(self, rhs: Self) -> Self {
        match (self, rhs) {
            (TriBool::True, _) | (_, TriBool::True) => TriBool::True,
            (TriBool::False, TriBool::False) => TriBool::False,
            _ => TriBool::Unknown,
        }
    }
}

#[derive(Debug, Clone, Default)]
pub struct MacroEnv {
    pub defined: HashMap<String, i64>,
    pub undefined: HashSet<String>,
}

impl MacroEnv {
    pub fn from_context(
        keyword_states: &BTreeMap<String, bool>,
        target: u32,
        stage_macro: Option<&str>,
    ) -> Self {
        let mut env = Self::default();
        // Default Unity Desktop D3D11 environment (matching Rider baseline)
        env.defined.insert("SHADER_API_D3D11".into(), 1);
        env.defined.insert("SHADER_API_DESKTOP".into(), 1);
        env.defined.insert("SHADER_TARGET".into(), target as i64);
        if let Some(sm) = stage_macro {
            env.defined.insert(sm.into(), 1);
        }
        // Known opposite APIs explicitly undefined so API guards evaluate cleanly
        for api in [
            "SHADER_API_GLES",
            "SHADER_API_GLES3",
            "SHADER_API_GLCORE",
            "SHADER_API_METAL",
            "SHADER_API_VULKAN",
            "SHADER_API_MOBILE",
        ] {
            if !env.defined.contains_key(api) {
                env.undefined.insert(api.into());
            }
        }
        for (kw, &on) in keyword_states {
            if on {
                env.defined.insert(kw.clone(), 1);
                env.undefined.remove(kw);
            } else {
                env.defined.remove(kw);
                env.undefined.insert(kw.clone());
            }
        }
        env
    }

    pub fn is_defined(&self, name: &str) -> TriBool {
        if self.defined.contains_key(name) {
            TriBool::True
        } else if self.undefined.contains(name) {
            TriBool::False
        } else {
            TriBool::Unknown
        }
    }

    pub fn value_of(&self, name: &str) -> Option<i64> {
        if let Some(&v) = self.defined.get(name) {
            Some(v)
        } else if self.undefined.contains(name) {
            Some(0)
        } else {
            None
        }
    }
}

#[derive(Debug, Clone)]
pub struct ProjectionResult {
    pub projected_text: String,
    pub inactive_regions: Vec<Range>,
    pub active_lines: Vec<bool>,
}

#[derive(Debug, Clone)]
struct Frame {
    parent_active: bool,
    /// Whether this `#if` chain had a deterministically known outcome.
    resolved: bool,
    /// Has any branch in this chain already been taken as True?
    any_taken: bool,
    /// Is the current branch active?
    branch_active: bool,
}

/// Perform partial preprocessor evaluation on `text`, producing:
/// 1. `projected_text`: identical line count and column offsets for all active code;
///    inactive lines and resolved `#if/#elif/#else/#endif` wrapper lines replaced with spaces.
/// 2. `inactive_regions`: merged line ranges for Winc `textDocument/inactiveRegions`.
/// 3. `active_lines`: per-line activity mask (0-based).
pub fn project_source(text: &str, base_env: &MacroEnv, is_shaderlab: bool) -> ProjectionResult {
    project_programs(text, base_env, is_shaderlab, |_| None)
}

pub fn project_programs(
    text: &str,
    base_env: &MacroEnv,
    is_shaderlab: bool,
    mut program: impl FnMut(u32) -> Option<MacroEnv>,
) -> ProjectionResult {
    let mut shared = MacroEnv::default();
    let mut global = MacroEnv::default();
    let mut in_shared = false;
    let mut subshader = false;
    let mut local_names = HashSet::<String>::new();
    let raw_lines: Vec<&str> = text.split('\n').collect();
    let total = raw_lines.len();

    let mut env = base_env.clone();
    let mut active_lines = vec![true; total];
    let mut strip_lines = vec![false; total];
    let mut stack: Vec<Frame> = Vec::new();
    let mut in_hlsl_block = !is_shaderlab;
    let mut in_block_comment = false;

    for i in 0..total {
        let raw = raw_lines[i];
        let line_no_cr = raw.strip_suffix('\r').unwrap_or(raw);
        let code = strip_comments_preserving_state(line_no_cr, &mut in_block_comment);
        let trimmed = code.trim();

        if is_shaderlab {
            if !in_hlsl_block && trimmed.starts_with("SubShader") {
                subshader = true;
                shared = global.clone();
            }
            if matches!(
                trimmed,
                "HLSLPROGRAM" | "CGPROGRAM" | "HLSLINCLUDE" | "CGINCLUDE"
            ) {
                in_shared = trimmed.ends_with("INCLUDE");
                env = program(i as u32).unwrap_or_else(|| base_env.clone());
                for key in &local_names {
                    if !env.defined.contains_key(key) {
                        env.undefined.insert(key.clone());
                    }
                }
                for (key, value) in &shared.defined {
                    env.undefined.remove(key);
                    env.defined.insert(key.clone(), *value);
                }
                for key in &shared.undefined {
                    env.defined.remove(key);
                    env.undefined.insert(key.clone());
                }
                in_hlsl_block = true;
                stack.clear();
                continue;
            }
            if matches!(trimmed, "ENDHLSL" | "ENDCG") {
                if in_shared && !subshader {
                    global = shared.clone();
                }
                in_hlsl_block = false;
                stack.clear();
                continue;
            }
        }

        if !in_hlsl_block {
            continue;
        }

        let parent_active = stack.last().map(|f| f.branch_active).unwrap_or(true);

        if let Some(after_hash) = trimmed.strip_prefix('#') {
            let dir_line = after_hash.trim_start();
            if let Some(rest) = strip_directive_word(dir_line, "ifdef") {
                let name = rest.split_whitespace().next().unwrap_or("");
                let cond = env.is_defined(name);
                push_if_frame(&mut stack, parent_active, cond, &mut strip_lines, i);
                continue;
            }
            if let Some(rest) = strip_directive_word(dir_line, "ifndef") {
                let name = rest.split_whitespace().next().unwrap_or("");
                let cond = env.is_defined(name).not();
                push_if_frame(&mut stack, parent_active, cond, &mut strip_lines, i);
                continue;
            }
            if let Some(rest) = strip_directive_word(dir_line, "if") {
                let cond = eval_expr(rest, &env);
                push_if_frame(&mut stack, parent_active, cond, &mut strip_lines, i);
                continue;
            }
            if let Some(rest) = strip_directive_word(dir_line, "elif") {
                if let Some(top) = stack.last_mut() {
                    if !top.parent_active {
                        top.branch_active = false;
                        active_lines[i] = false;
                        strip_lines[i] = true;
                    } else if top.resolved {
                        strip_lines[i] = true;
                        if top.any_taken {
                            top.branch_active = false;
                        } else {
                            match eval_expr(rest, &env) {
                                TriBool::True => {
                                    top.any_taken = true;
                                    top.branch_active = true;
                                }
                                TriBool::False => {
                                    top.branch_active = false;
                                }
                                TriBool::Unknown => {
                                    top.resolved = false;
                                    top.branch_active = true;
                                    strip_lines[i] = false;
                                }
                            }
                        }
                    } else {
                        top.branch_active = true;
                    }
                }
                continue;
            }
            if strip_directive_word(dir_line, "else").is_some() {
                if let Some(top) = stack.last_mut() {
                    if !top.parent_active {
                        top.branch_active = false;
                        active_lines[i] = false;
                        strip_lines[i] = true;
                    } else if top.resolved {
                        strip_lines[i] = true;
                        top.branch_active = !top.any_taken;
                        if top.branch_active {
                            top.any_taken = true;
                        }
                    } else {
                        top.branch_active = true;
                    }
                }
                continue;
            }
            if strip_directive_word(dir_line, "endif").is_some() {
                if let Some(top) = stack.pop() {
                    if !top.parent_active {
                        active_lines[i] = false;
                        strip_lines[i] = true;
                    } else if top.resolved {
                        strip_lines[i] = true;
                    }
                }
                continue;
            }
            if let Some(rest) = strip_directive_word(dir_line, "define") {
                if let Some((name, val_str)) = parse_define(rest) {
                    if parent_active {
                        let val = val_str
                            .and_then(|s| parse_int_literal(s.trim()))
                            .unwrap_or(1);
                        if in_shared {
                            shared.defined.insert(name.clone(), val);
                            shared.undefined.remove(&name);
                        } else if is_shaderlab {
                            local_names.insert(name.clone());
                        }
                        env.defined.insert(name.clone(), val);
                        env.undefined.remove(&name);
                    } else {
                        // A local `#define` sitting inside a deterministically inactive branch:
                        // mark it explicitly undefined unless already defined in an active branch!
                        // This accurately resolves URP/LRP derived macros like
                        // `REQUIRES_TANGENT_SPACE_VIEW_DIR_INTERPOLATOR`.
                        if !env.defined.contains_key(&name) {
                            env.undefined.insert(name);
                        }
                    }
                }
            } else if let Some(rest) = strip_directive_word(dir_line, "undef") {
                if parent_active {
                    if let Some(name) = rest.split_whitespace().next() {
                        if in_shared {
                            shared.defined.remove(name);
                            shared.undefined.insert(name.to_string());
                        }
                        env.defined.remove(name);
                        env.undefined.insert(name.to_string());
                    }
                }
            }
        }

        if !parent_active {
            active_lines[i] = false;
            strip_lines[i] = true;
        }
    }

    // Build projected text preserving exact line count, line endings, and active column offsets
    let mut out = String::with_capacity(text.len());
    for i in 0..total {
        if i > 0 {
            out.push('\n');
        }
        let raw = raw_lines[i];
        let (body, cr) = match raw.strip_suffix('\r') {
            Some(b) => (b, "\r"),
            None => (raw, ""),
        };
        if strip_lines[i] {
            for _ in 0..body.len() {
                out.push(' ');
            }
            out.push_str(cr);
        } else {
            out.push_str(raw);
        }
    }

    let inactive_regions = inactive_ranges(&raw_lines, &active_lines);
    ProjectionResult {
        projected_text: out,
        inactive_regions,
        active_lines,
    }
}

impl ProjectionResult {
    // Inside an entry only its stage is meaningful. Outside, expose lines
    // visible in any stage and remember which stage made the line reachable.
    pub fn merge_stage(
        &mut self,
        text: &str,
        other: Self,
        stages: &mut [Option<crate::ShaderStageKind>],
        stage: crate::ShaderStageKind,
    ) {
        let mut out = String::with_capacity(text.len());
        for (i, (a, b)) in self
            .projected_text
            .split('\n')
            .zip(other.projected_text.split('\n'))
            .enumerate()
        {
            if i != 0 {
                out.push('\n');
            }
            if stages[i] == Some(stage)
                || (stages[i].is_none() && !self.active_lines[i] && other.active_lines[i])
            {
                out.push_str(b);
                self.active_lines[i] = other.active_lines[i];
                stages[i] = Some(stage);
            } else {
                out.push_str(a);
            }
        }
        self.projected_text = out;
        self.inactive_regions =
            inactive_ranges(&text.split('\n').collect::<Vec<_>>(), &self.active_lines);
    }
}

fn inactive_ranges(raw_lines: &[&str], active_lines: &[bool]) -> Vec<Range> {
    let total = raw_lines.len();
    // Merge contiguous inactive lines into LSP ranges for textDocument/inactiveRegions
    let mut inactive_regions = Vec::new();
    let mut idx = 0usize;
    while idx < total {
        if !active_lines[idx] {
            let start = idx;
            while idx + 1 < total && !active_lines[idx + 1] {
                idx += 1;
            }
            let end = idx;
            let end_len = raw_lines[end]
                .strip_suffix('\r')
                .unwrap_or(raw_lines[end])
                .encode_utf16()
                .count() as u32;
            inactive_regions.push(Range::new(start as u32, 0, end as u32, end_len));
        }
        idx += 1;
    }

    inactive_regions
}

fn push_if_frame(
    stack: &mut Vec<Frame>,
    parent_active: bool,
    cond: TriBool,
    strip_lines: &mut [bool],
    line_idx: usize,
) {
    if !parent_active {
        stack.push(Frame {
            parent_active: false,
            resolved: true,
            any_taken: true,
            branch_active: false,
        });
        strip_lines[line_idx] = true;
        return;
    }
    match cond {
        TriBool::True => {
            stack.push(Frame {
                parent_active: true,
                resolved: true,
                any_taken: true,
                branch_active: true,
            });
            strip_lines[line_idx] = true;
        }
        TriBool::False => {
            stack.push(Frame {
                parent_active: true,
                resolved: true,
                any_taken: false,
                branch_active: false,
            });
            strip_lines[line_idx] = true;
        }
        TriBool::Unknown => {
            stack.push(Frame {
                parent_active: true,
                resolved: false,
                any_taken: false,
                branch_active: true,
            });
        }
    }
}

fn strip_directive_word<'a>(s: &'a str, word: &str) -> Option<&'a str> {
    let rest = s.strip_prefix(word)?;
    if rest.is_empty() || rest.starts_with(|c: char| c.is_whitespace() || c == '(' || c == '!') {
        Some(rest.trim_start())
    } else {
        None
    }
}

fn parse_define(rest: &str) -> Option<(String, Option<&str>)> {
    let mut end = 0;
    for (i, ch) in rest.char_indices() {
        if i == 0 && !(ch.is_ascii_alphabetic() || ch == '_') {
            return None;
        }
        if ch.is_ascii_alphanumeric() || ch == '_' {
            end = i + ch.len_utf8();
        } else {
            break;
        }
    }
    if end == 0 {
        return None;
    }
    let name = rest[..end].to_string();
    let after = &rest[end..];
    // Function-like macro `#define FOO(x) ...` — still record symbol name as defined
    if after.starts_with('(') {
        return Some((name, None));
    }
    let val = after.trim();
    Some((name, if val.is_empty() { None } else { Some(val) }))
}

pub(crate) fn strip_comments_preserving_state(line: &str, in_block: &mut bool) -> String {
    let bytes = line.as_bytes();
    let mut out = String::with_capacity(line.len());
    let mut i = 0;
    while i < bytes.len() {
        if *in_block {
            if i + 1 < bytes.len() && bytes[i] == b'*' && bytes[i + 1] == b'/' {
                *in_block = false;
                i += 2;
            } else {
                i += 1;
            }
        } else if i + 1 < bytes.len() && bytes[i] == b'/' && bytes[i + 1] == b'/' {
            break;
        } else if i + 1 < bytes.len() && bytes[i] == b'/' && bytes[i + 1] == b'*' {
            *in_block = true;
            i += 2;
        } else {
            let ch = line[i..].chars().next().unwrap();
            out.push(ch);
            i += ch.len_utf8();
        }
    }
    out
}

// --- Preprocessor expression evaluator (three-valued) ---

#[derive(Debug, Clone, PartialEq, Eq)]
enum Tok {
    Ident(String),
    Num(i64),
    LParen,
    RParen,
    Bang,
    AndAnd,
    OrOr,
    EqEq,
    NotEq,
    Lt,
    Le,
    Gt,
    Ge,
    Plus,
    Minus,
    Other,
}

fn tokenize(s: &str) -> Vec<Tok> {
    let mut out = Vec::new();
    let b = s.as_bytes();
    let mut i = 0;
    while i < b.len() {
        match b[i] {
            c if c.is_ascii_whitespace() => i += 1,
            b'(' => {
                out.push(Tok::LParen);
                i += 1;
            }
            b')' => {
                out.push(Tok::RParen);
                i += 1;
            }
            b'&' if i + 1 < b.len() && b[i + 1] == b'&' => {
                out.push(Tok::AndAnd);
                i += 2;
            }
            b'|' if i + 1 < b.len() && b[i + 1] == b'|' => {
                out.push(Tok::OrOr);
                i += 2;
            }
            b'=' if i + 1 < b.len() && b[i + 1] == b'=' => {
                out.push(Tok::EqEq);
                i += 2;
            }
            b'!' if i + 1 < b.len() && b[i + 1] == b'=' => {
                out.push(Tok::NotEq);
                i += 2;
            }
            b'!' => {
                out.push(Tok::Bang);
                i += 1;
            }
            b'<' if i + 1 < b.len() && b[i + 1] == b'=' => {
                out.push(Tok::Le);
                i += 2;
            }
            b'<' => {
                out.push(Tok::Lt);
                i += 1;
            }
            b'>' if i + 1 < b.len() && b[i + 1] == b'=' => {
                out.push(Tok::Ge);
                i += 2;
            }
            b'>' => {
                out.push(Tok::Gt);
                i += 1;
            }
            b'+' => {
                out.push(Tok::Plus);
                i += 1;
            }
            b'-' => {
                out.push(Tok::Minus);
                i += 1;
            }
            c if c.is_ascii_digit() => {
                let start = i;
                while i < b.len() && (b[i].is_ascii_alphanumeric() || b[i] == b'_') {
                    i += 1;
                }
                let raw = &s[start..i];
                if let Some(n) = parse_int_literal(raw) {
                    out.push(Tok::Num(n));
                } else {
                    out.push(Tok::Other);
                }
            }
            c if c.is_ascii_alphabetic() || c == b'_' => {
                let start = i;
                while i < b.len() && (b[i].is_ascii_alphanumeric() || b[i] == b'_') {
                    i += 1;
                }
                out.push(Tok::Ident(s[start..i].to_string()));
            }
            _ => {
                out.push(Tok::Other);
                i += 1;
            }
        }
    }
    out
}

fn parse_int_literal(raw: &str) -> Option<i64> {
    let trimmed = raw.trim_end_matches(['u', 'U', 'l', 'L']);
    if let Some(hex) = trimmed
        .strip_prefix("0x")
        .or_else(|| trimmed.strip_prefix("0X"))
    {
        i64::from_str_radix(hex, 16).ok()
    } else {
        trimmed.parse::<i64>().ok()
    }
}

#[derive(Debug, Clone, Copy)]
enum Val {
    Int(i64),
    Unknown,
}

impl Val {
    fn to_tri(self) -> TriBool {
        match self {
            Val::Int(0) => TriBool::False,
            Val::Int(_) => TriBool::True,
            Val::Unknown => TriBool::Unknown,
        }
    }

    fn from_tri(t: TriBool) -> Self {
        match t {
            TriBool::True => Val::Int(1),
            TriBool::False => Val::Int(0),
            TriBool::Unknown => Val::Unknown,
        }
    }
}

struct Parser<'a> {
    toks: Vec<Tok>,
    pos: usize,
    env: &'a MacroEnv,
}

impl<'a> Parser<'a> {
    fn peek(&self) -> Option<&Tok> {
        self.toks.get(self.pos)
    }

    fn next(&mut self) -> Option<Tok> {
        if self.pos < self.toks.len() {
            let t = self.toks[self.pos].clone();
            self.pos += 1;
            Some(t)
        } else {
            None
        }
    }

    fn parse_or(&mut self) -> Val {
        let mut lhs = self.parse_and();
        while matches!(self.peek(), Some(Tok::OrOr)) {
            self.next();
            let rhs = self.parse_and();
            lhs = Val::from_tri(lhs.to_tri().or(rhs.to_tri()));
        }
        lhs
    }

    fn parse_and(&mut self) -> Val {
        let mut lhs = self.parse_eq();
        while matches!(self.peek(), Some(Tok::AndAnd)) {
            self.next();
            let rhs = self.parse_eq();
            lhs = Val::from_tri(lhs.to_tri().and(rhs.to_tri()));
        }
        lhs
    }

    fn parse_eq(&mut self) -> Val {
        let mut lhs = self.parse_rel();
        while matches!(self.peek(), Some(Tok::EqEq | Tok::NotEq)) {
            let op = self.next().unwrap();
            let rhs = self.parse_rel();
            lhs = match (lhs, rhs) {
                (Val::Int(a), Val::Int(b)) => {
                    let ok = if op == Tok::EqEq { a == b } else { a != b };
                    Val::Int(if ok { 1 } else { 0 })
                }
                _ => Val::Unknown,
            };
        }
        lhs
    }

    fn parse_rel(&mut self) -> Val {
        let mut lhs = self.parse_add();
        while matches!(self.peek(), Some(Tok::Lt | Tok::Le | Tok::Gt | Tok::Ge)) {
            let op = self.next().unwrap();
            let rhs = self.parse_add();
            lhs = match (lhs, rhs) {
                (Val::Int(a), Val::Int(b)) => {
                    let ok = match op {
                        Tok::Lt => a < b,
                        Tok::Le => a <= b,
                        Tok::Gt => a > b,
                        Tok::Ge => a >= b,
                        _ => false,
                    };
                    Val::Int(if ok { 1 } else { 0 })
                }
                _ => Val::Unknown,
            };
        }
        lhs
    }

    fn parse_add(&mut self) -> Val {
        let mut lhs = self.parse_unary();
        while matches!(self.peek(), Some(Tok::Plus | Tok::Minus)) {
            let op = self.next().unwrap();
            let rhs = self.parse_unary();
            lhs = match (lhs, rhs) {
                (Val::Int(a), Val::Int(b)) => {
                    if op == Tok::Plus {
                        Val::Int(a.saturating_add(b))
                    } else {
                        Val::Int(a.saturating_sub(b))
                    }
                }
                _ => Val::Unknown,
            };
        }
        lhs
    }

    fn parse_unary(&mut self) -> Val {
        match self.peek() {
            Some(Tok::Bang) => {
                self.next();
                let v = self.parse_unary();
                Val::from_tri(v.to_tri().not())
            }
            Some(Tok::Minus) => {
                self.next();
                match self.parse_unary() {
                    Val::Int(n) => Val::Int(-n),
                    Val::Unknown => Val::Unknown,
                }
            }
            Some(Tok::Plus) => {
                self.next();
                self.parse_unary()
            }
            _ => self.parse_primary(),
        }
    }

    fn parse_primary(&mut self) -> Val {
        match self.next() {
            Some(Tok::LParen) => {
                let v = self.parse_or();
                if matches!(self.peek(), Some(Tok::RParen)) {
                    self.next();
                }
                v
            }
            Some(Tok::Num(n)) => Val::Int(n),
            Some(Tok::Ident(ref id)) if id == "defined" => {
                let has_paren = matches!(self.peek(), Some(Tok::LParen));
                if has_paren {
                    self.next();
                }
                let res = match self.next() {
                    Some(Tok::Ident(name)) => Val::from_tri(self.env.is_defined(&name)),
                    _ => Val::Unknown,
                };
                if has_paren && matches!(self.peek(), Some(Tok::RParen)) {
                    self.next();
                }
                res
            }
            Some(Tok::Ident(name)) => match self.env.value_of(&name) {
                Some(n) => Val::Int(n),
                None => Val::Unknown,
            },
            _ => Val::Unknown,
        }
    }
}

pub fn eval_expr(expr: &str, env: &MacroEnv) -> TriBool {
    let toks = tokenize(expr);
    if toks.is_empty() {
        return TriBool::Unknown;
    }
    let mut p = Parser { toks, pos: 0, env };
    p.parse_or().to_tri()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn resolves_derived_macro_in_lrp_pattern() {
        let src = "\
#ifndef GUARD
#define GUARD
#if defined(_PARALLAXMAP) && defined(_ALPHATEST_ON)
#define REQUIRES_TANGENT_SPACE_VIEW_DIR_INTERPOLATOR
#endif
struct V {
#if defined(_ALPHATEST_ON)
    float2 uv : TEXCOORD0;
#endif
#if defined(REQUIRES_TANGENT_SPACE_VIEW_DIR_INTERPOLATOR)
    half3 viewDirTS : TEXCOORD1;
#endif
    float4 positionCS : SV_POSITION;
};
#endif";

        // Case 1: OFF
        let mut kw = BTreeMap::new();
        kw.insert("_ALPHATEST_ON".into(), false);
        kw.insert("_PARALLAXMAP".into(), false);
        let env = MacroEnv::from_context(&kw, 20, Some("SHADER_STAGE_VERTEX"));
        let p = project_source(src, &env, false);
        assert_eq!(p.projected_text.lines().count(), src.lines().count());
        assert!(!p.projected_text.contains("float2 uv"));
        assert!(!p.projected_text.contains("half3 viewDirTS"));
        assert!(p.projected_text.contains("float4 positionCS"));
        assert!(!p.active_lines[7]);
        assert!(!p.active_lines[10]);
        assert!(p.active_lines[12]);

        // Case 2: A only
        kw.insert("_ALPHATEST_ON".into(), true);
        let env_a = MacroEnv::from_context(&kw, 20, Some("SHADER_STAGE_VERTEX"));
        let pa = project_source(src, &env_a, false);
        assert!(pa.projected_text.contains("float2 uv"));
        assert!(!pa.projected_text.contains("half3 viewDirTS"));
        assert!(pa.active_lines[7]);
        assert!(!pa.active_lines[10]);

        // Case 3: A + P
        kw.insert("_PARALLAXMAP".into(), true);
        let env_ap = MacroEnv::from_context(&kw, 20, Some("SHADER_STAGE_VERTEX"));
        let pap = project_source(src, &env_ap, false);
        assert!(pap.projected_text.contains("float2 uv"));
        assert!(pap.projected_text.contains("half3 viewDirTS"));
        assert!(pap.active_lines[7]);
        assert!(pap.active_lines[10]);
    }
}

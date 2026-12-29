//! Route position-dependent queries to a single, unprojected ShaderLab program.
//! Unsupported requests continue through the ordinary language server.
use super::*;
use shaderlab::EntryPoint;

impl DocState {
    pub(crate) fn context_at(&self, pos: Position) -> Option<&ShaderContext> {
        if self.is_shaderlab() {
            self.available_contexts
                .iter()
                .find(|c| c.block_start_line < pos.line && pos.line < c.block_end_line)
        } else {
            self.active_context()
        }
    }

    // An incoming call is evidence for that function only. Do not let a
    // previous F12 choose the stage for a different helper in the same tab.
    pub(super) fn navigation_extent(&self, start: u32) -> std::ops::RangeInclusive<u32> {
        let mut comment = false;
        let mut depth = 0usize;
        for (i, line) in self.text.split('\n').enumerate().skip(start as usize) {
            let code = preprocessor::strip_comments_preserving_state(line, &mut comment);
            if code.trim_start().starts_with('#') {
                continue;
            }
            for c in code.chars() {
                match c {
                    '{' => depth += 1,
                    '}' => {
                        depth = depth.saturating_sub(1);
                        if depth == 0 {
                            return start..=i as u32;
                        }
                    }
                    ';' if depth == 0 => return start..=start,
                    _ => {}
                }
            }
        }
        start..=start
    }

    fn caller_mask(&self, pos: Position) -> u8 {
        self.callers
            .get(pos.line as usize)
            .copied()
            .unwrap_or_default()
    }

    pub(crate) fn stage_at(&self, ctx: &ShaderContext, pos: Position) -> Option<ShaderStageKind> {
        let mask = self.caller_mask(pos);
        if let Some(stage) = self
            .inherited_stage
            .as_ref()
            .filter(|(_, range)| range.contains(&pos.line))
            .map(|(s, _)| *s)
            .filter(|s| {
                ctx.entry_points.iter().any(|e| e.stage == *s)
                    && (mask == 0 || mask == EXTERNAL || mask & bit(*s) != 0)
            })
        {
            return Some(stage);
        }
        if mask == EXTERNAL || mask.count_ones() > 1 {
            return None;
        }
        ctx.entry_points
            .iter()
            .find(|ep| bit(ep.stage) == mask)
            .or_else(|| ctx.primary_entry())
            .map(|ep| ep.stage)
    }

    pub(crate) fn member_at(&self, pos: Position) -> bool {
        let offset = protocol::utf16_pos_to_byte_offset(
            &self.text,
            pos.line as usize,
            pos.character as usize,
        );
        self.text[..offset]
            .trim_end_matches(|c: char| c.is_ascii_alphanumeric() || c == '_')
            .ends_with('.')
    }
}

// Reachability is a set, since a helper may be called by several entry points.
// Compute a fixed point per program, ignoring inactive calls and keeping cycles bounded.
// A helper in an include can have all its callers outside the current file.
const EXTERNAL: u8 = 1 << 7;
pub(super) fn bit(stage: ShaderStageKind) -> u8 {
    1 << stage as u8
}

#[derive(Default)]
struct Function {
    calls: Vec<String>,
    lines: Vec<std::ops::RangeInclusive<usize>>,
    reached: u8,
}

#[derive(Default)]
struct Calls {
    functions: HashMap<String, Function>,
    pending: Option<(String, usize)>,
    body: Option<(String, usize)>,
    depth: usize,
    parens: usize,
    comment: bool,
    previous: String,
}

impl Calls {
    fn feed(&mut self, line: usize, raw: &str) {
        let text = preprocessor::strip_comments_preserving_state(raw, &mut self.comment);
        if text.trim_start().starts_with('#') {
            return;
        }
        let mut code = text.as_str();
        while !code.is_empty() {
            let n = code
                .bytes()
                .take_while(|c| c.is_ascii_alphanumeric() || *c == b'_')
                .count();
            if n != 0 {
                self.previous.clear();
                self.previous.push_str(&code[..n]);
                code = &code[n..];
                continue;
            }
            let ch = code.chars().next().unwrap();
            code = &code[ch.len_utf8()..];
            if ch.is_whitespace() {
                continue;
            }
            match ch {
                '(' => {
                    if !self.previous.is_empty() {
                        if self.depth == 0 && self.parens == 0 {
                            self.pending = Some((self.previous.clone(), line));
                        } else if let Some((name, _)) = &self.body {
                            self.functions
                                .entry(name.clone())
                                .or_default()
                                .calls
                                .push(self.previous.clone());
                        }
                    }
                    self.parens += 1;
                }
                ')' => self.parens = self.parens.saturating_sub(1),
                '{' => {
                    if self.depth == 0 {
                        self.body = self.pending.take();
                    }
                    self.depth += 1;
                }
                '}' => {
                    self.depth = self.depth.saturating_sub(1);
                    if self.depth == 0 {
                        self.finish(line);
                        self.parens = 0;
                    }
                }
                ';' => {
                    self.pending = None;
                    self.parens = 0;
                }
                _ => {}
            }
            self.previous.clear();
        }
    }

    fn finish(&mut self, line: usize) {
        if let Some((name, start)) = self.body.take() {
            self.functions
                .entry(name)
                .or_default()
                .lines
                .push(start..=line);
        }
    }

    fn propagate(mut self, ctx: &ShaderContext, filter: Option<ShaderStageKind>, out: &mut [u8]) {
        if ctx.entry_points.len() > 1
            && !ctx
                .entry_points
                .iter()
                .any(|ep| self.functions.contains_key(&ep.name))
        {
            for f in self.functions.values() {
                for range in &f.lines {
                    for mask in &mut out[range.clone()] {
                        if *mask == 0 {
                            *mask = EXTERNAL;
                        }
                    }
                }
            }
            return;
        }
        let mut todo = Vec::new();
        for ep in &ctx.entry_points {
            if filter.is_none_or(|s| s == ep.stage) {
                todo.push((ep.name.clone(), bit(ep.stage)));
            }
        }
        while let Some((name, stage)) = todo.pop() {
            let Some(f) = self.functions.get_mut(&name) else {
                continue;
            };
            if f.reached & stage != 0 {
                continue;
            }
            f.reached |= stage;
            for range in &f.lines {
                for mask in &mut out[range.clone()] {
                    *mask = (*mask & !EXTERNAL) | stage;
                }
            }
            for next in &f.calls {
                todo.push((next.clone(), stage));
            }
        }
    }
}

impl DocState {
    pub(super) fn collect_callers(
        &self,
        projection: &ProjectionResult,
        stage: Option<ShaderStageKind>,
        split: bool,
        out: &mut [u8],
    ) {
        let mut calls = Calls::default();
        let mut current: Option<&ShaderContext> = None;
        for (line, raw) in projection.projected_text.split('\n').enumerate() {
            let ctx = self.context_at(Position {
                line: line as u32,
                character: 0,
            });
            if current.map(|c| c.block_start_line) != ctx.map(|c| c.block_start_line) {
                if let Some(old) = current {
                    calls.finish(line.saturating_sub(1));
                    std::mem::take(&mut calls).propagate(
                        old,
                        if split {
                            stage.or_else(|| old.primary_entry().map(|e| e.stage))
                        } else {
                            None
                        },
                        out,
                    );
                }
                current = ctx;
            }
            if ctx.is_some() {
                calls.feed(line, raw);
            }
        }
        if let Some(ctx) = current {
            calls.finish(out.len().saturating_sub(1));
            calls.propagate(
                ctx,
                if split {
                    stage.or_else(|| ctx.primary_entry().map(|e| e.stage))
                } else {
                    None
                },
                out,
            );
        }
    }
}

#[derive(serde::Deserialize)]
struct Hit {
    name: String,
    #[serde(rename = "type")]
    ty: String,
    signature: Option<String>,
    kind: Option<u32>,
    uri: Option<String>,
    line: u32,
    column: u32,
    #[serde(rename = "endLine")]
    end_line: u32,
    #[serde(rename = "endColumn")]
    end_column: u32,
}

impl OwnselfWorker {
    // Share the full identity with foreground queries, including negative keywords.
    fn payload(
        doc: &DocState,
        ctx: &ShaderContext,
        pos: Position,
        op: &str,
        entry: Option<&EntryPoint>,
        stage_override: Option<ShaderStageKind>,
    ) -> Value {
        let mut defined = BTreeMap::new();
        let mut undefined = Vec::new();
        let stage = stage_override
            .or_else(|| entry.map(|ep| ep.stage))
            .or_else(|| doc.stage_at(ctx, pos))
            .or_else(|| ctx.primary_entry().map(|e| e.stage));
        for (kw, on) in doc.keywords_for(ctx) {
            if on && stage.is_none_or(|st| ctx.keyword_in_stage(&kw, st)) {
                defined.insert(kw, 1u32);
            } else {
                undefined.push(kw);
            }
        }
        if let Some(st) = stage {
            defined.insert(stage_to_macro(st).into(), 1);
        }
        if matches!(ctx.target, 20 | 25 | 30 | 35 | 40 | 45 | 46 | 50) {
            defined.insert("SHADER_TARGET".into(), ctx.target);
        }
        json!({
            "op":op, "uri":doc.uri, "position":pos, "shader":ctx.shader_path,
            "line":ctx.block_start_line, "entry":entry.map(|e| &e.name),
            "variant":{"mode":"editor","platform":"desktop","definedMacros":defined,"undefinedMacros":undefined}
        })
    }

    pub(crate) fn warm(&mut self, doc: &DocState) {
        let Some(ctx) = doc.active_context() else {
            return;
        };
        if ctx
            .shader_path
            .extension()
            .is_some_and(|e| e.eq_ignore_ascii_case("shader"))
        {
            let _ = self.notify(
                "winc/warm",
                Self::payload(
                    doc,
                    ctx,
                    Position {
                        line: 0,
                        character: 0,
                    },
                    "warm",
                    None,
                    None,
                ),
            );
        }
    }

    pub(crate) fn program(
        &mut self,
        doc: &DocState,
        pos: Position,
        op: &str,
        entry: Option<&EntryPoint>,
    ) -> Option<Value> {
        let ctx = doc.context_at(pos)?;
        if !ctx.shader_path.extension()?.eq_ignore_ascii_case("shader") {
            return None;
        }
        let mut hits: Vec<Hit> = Vec::new();
        let mut answered = false;
        let mut seen = 0u8;
        let mut mask = doc.caller_mask(pos);
        let mut selected = entry.map(|ep| ep.stage).or_else(|| doc.stage_at(ctx, pos));
        // A lexical union only bounds the possible stages. Resolve ambiguous
        // paths with the active program's overload bindings.
        if (mask == EXTERNAL || mask.count_ones() > 1) && selected.is_none() {
            let original = mask;
            mask = 0;
            let mut checked = 0;
            for ep in &ctx.entry_points {
                if checked & bit(ep.stage) != 0
                    || (original != EXTERNAL && original & bit(ep.stage) == 0)
                {
                    continue;
                }
                checked |= bit(ep.stage);
                let mut query = Self::payload(doc, ctx, pos, "callers", None, Some(ep.stage));
                query["roots"] = json!(ctx
                    .entry_points
                    .iter()
                    .filter(|e| e.stage == ep.stage)
                    .map(|e| &e.name)
                    .collect::<Vec<_>>());
                if self
                    .call("winc/program", query)
                    .ok()?
                    .as_array()
                    .is_some_and(|v| !v.is_empty())
                {
                    mask |= bit(ep.stage);
                }
            }
            if mask == 0 {
                if original != EXTERNAL {
                    mask = original;
                } else {
                    selected = ctx.primary_entry().map(|e| e.stage);
                }
            }
        } else if mask == EXTERNAL {
            mask = 0;
        }

        for stage in ctx
            .entry_points
            .iter()
            .map(|e| Some(e.stage))
            .chain(std::iter::once(None))
        {
            if let Some(st) = stage {
                if seen & bit(st) != 0
                    || selected.is_some_and(|s| s != st)
                    || (selected.is_none() && mask != 0 && mask & bit(st) == 0)
                {
                    continue;
                }
                seen |= bit(st);
            } else if seen != 0 {
                break;
            }
            let response = self
                .call(
                    "winc/program",
                    Self::payload(doc, ctx, pos, op, entry, stage),
                )
                .ok()?;
            if let Ok(batch) = serde_json::from_value::<Vec<Hit>>(response) {
                answered = true;
                hits.extend(batch);
            }
        }
        if !answered {
            return None;
        }
        if seen.count_ones() > 1 && matches!(op, "definition" | "entry") {
            let mut locations = HashSet::new();
            hits.retain(|h| {
                locations.insert((h.uri.clone(), h.line, h.column, h.end_line, h.end_column))
            });
        } else if seen.count_ones() > 1 {
            let mut unique = HashSet::new();
            hits.retain(|h| {
                unique.insert((
                    h.uri.clone(),
                    h.line,
                    h.column,
                    h.name.clone(),
                    h.signature.clone(),
                    h.ty.clone(),
                ))
            });
        }
        match op {
            "complete" | "scope" => Some(Value::Array(
                hits.into_iter()
                    .map(|h| {
                        json!({
                            "label":h.name,"kind":h.kind.unwrap_or(5),"detail":h.signature.unwrap_or_else(||format!("{} {}",h.ty,h.name))
                        })
                    })
                    .collect(),
            )),
            "hover" | "overloads" => {
                let mut lines = hits.into_iter().filter_map(|h|h.signature.or_else(||
                    (!h.ty.is_empty() && h.ty!="unknown" && h.ty!="?").then(||format!("{} {}",h.ty,h.name))
                )).collect::<Vec<_>>();
                lines.sort();
                lines.dedup();
                if lines.is_empty(){return None;}
                Some(json!({"contents":{"kind":"markdown","value":format!("```hlsl\n{}\n```",lines.join("\n"))}}))
            }
            _ => Some(Value::Array(
                hits.into_iter()
                    .filter_map(|h| {
                        Some(json!(Location {
                            uri: h.uri?,
                            range: Range::new(h.line, h.column, h.end_line, h.end_column)
                        }))
                    })
                    .collect(),
            )),
        }
    }
}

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

#[derive(serde::Deserialize)]
struct Hit {
    name: String,
    #[serde(rename = "type")]
    ty: String,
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
    ) -> Value {
        let mut defined = BTreeMap::new();
        let mut undefined = Vec::new();
        let stage = entry.or_else(|| ctx.primary_entry()).map(|ep| ep.stage);
        for (kw, on) in doc.keywords_for(ctx) {
            if on && stage.is_none_or(|st| ctx.keyword_in_stage(&kw, st)) {
                defined.insert(kw, 1u32);
            } else {
                undefined.push(kw);
            }
        }
        if let Some(ep) = entry.or_else(|| ctx.primary_entry()) {
            defined.insert(stage_to_macro(ep.stage).into(), 1);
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
        let response = self
            .call("winc/program", Self::payload(doc, ctx, pos, op, entry))
            .ok()?;
        let hits: Vec<Hit> = serde_json::from_value(response).ok()?;
        match op {
            "complete" => Some(Value::Array(
                hits.into_iter()
                    .map(|h| {
                        json!({
                            "label":h.name,"kind":5,"detail":format!("{} {}",h.ty,h.name)
                        })
                    })
                    .collect(),
            )),
            "hover" => {
                let h = hits.first()?;
                if hits.len() != 1 || h.ty.is_empty() || h.ty == "unknown" {
                    return None;
                }
                Some(
                    json!({"contents":{"kind":"markdown","value":format!("```hlsl\n{} {}\n```",h.ty,h.name)}}),
                )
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

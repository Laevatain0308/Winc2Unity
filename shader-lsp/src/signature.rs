//! Parameter info for partially written calls. Use the backend's declaration hover
//! (including Unity includes) even when its strict overload resolver returns null.
mod headers;
use crate::{protocol::utf16_pos_to_byte_offset, DocState, OwnselfWorker, Position};
use crate::{ShaderIndex, UnityWorkspace};
use regex::Regex;
use serde_json::{json, Value};
use std::{
    borrow::Cow,
    collections::{HashMap, HashSet},
    sync::LazyLock,
};

static TRIVIA: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r#"(?s)/\*.*?(?:\*/|\z)|//[^\n]*|"(?:\\.|[^"\\])*(?:"|\z)"#).unwrap()
});
static DECL: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"\b([\w:]+(?:<[^()\n;{}]+>)?)\s+([\w:]+)\s*\(([^(){};]*)\)").unwrap());
static NUMBER: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"^(?:bool|int|uint|half|float|double|fixed|min16float)([1-4]?(?:x[1-4])?)$")
        .unwrap()
});

struct Call<'a> {
    name: &'a str,
    start: usize,
    args: Vec<&'a str>,
}

// Keep offsets stable for follow-up hover queries.
fn clean(text: &str) -> Cow<'_, str> {
    TRIVIA.replace_all(text, |c: &regex::Captures<'_>| {
        c[0].bytes()
            .map(|b| if b == b'\n' { '\n' } else { ' ' })
            .collect::<String>()
    })
}

fn identifier_before(text: &str) -> &str {
    text.trim_end()
        .rsplit(|c: char| !c.is_ascii_alphanumeric() && c != '_')
        .next()
        .unwrap_or_default()
}

fn call_at(prefix: &str) -> Option<Call<'_>> {
    let mut depth = 0;
    let mut end = prefix.len();
    let mut args = Vec::new();
    for (i, ch) in prefix.char_indices().rev() {
        match ch {
            ')' | ']' | '}' => depth += 1,
            '(' | '[' | '{' if depth > 0 => depth -= 1,
            ';' | '{' if depth == 0 => break,
            ',' if depth == 0 => {
                args.push(prefix[i + 1..end].trim());
                end = i;
            }
            '(' => {
                let before = prefix[..i].trim_end();
                let name = identifier_before(before);
                if name.is_empty() || matches!(name, "if" | "while" | "for" | "switch" | "defined")
                {
                    return None;
                }
                args.push(prefix[i + 1..end].trim());
                args.reverse();
                return Some(Call {
                    name,
                    start: before.len() - name.len(),
                    args,
                });
            }
            _ => {}
        }
    }
    None
}

#[derive(Clone)]
struct Overload {
    label: String,
    params: Vec<String>,
}

fn declarations(src: &str, name: &str) -> Vec<Overload> {
    let mut out = Vec::new();
    for c in DECL.captures_iter(src) {
        if &c[2] != name || matches!(&c[1], "return" | "else" | "case" | "discard") {
            continue;
        }
        let mut depth = 0usize;
        let params: Vec<_> = c[3]
            .split(|ch| match ch {
                '<' => {
                    depth += 1;
                    false
                }
                '>' => {
                    depth = depth.saturating_sub(1);
                    false
                }
                ',' => depth == 0,
                _ => false,
            })
            .map(|s| s.split_whitespace().collect::<Vec<_>>().join(" "))
            .filter(|s| !s.is_empty() && s != "void")
            .collect();
        let label = format!("{} {name}({})", &c[1], params.join(", "));
        if !out.iter().any(|o: &Overload| o.label == label) {
            out.push(Overload { label, params });
        }
    }
    out
}

fn hover(worker: &mut Option<OwnselfWorker>, doc: &DocState, offset: usize) -> Option<String> {
    let prefix = doc.projection.projected_text.get(..offset)?;
    let line = prefix.bytes().filter(|&b| b == b'\n').count();
    let character = prefix.rsplit('\n').next()?.encode_utf16().count();
    let raw = worker
        .as_mut()?
        .call(
            "textDocument/hover",
            json!({
                "textDocument":{"uri":doc.uri}, "position":{"line":line,"character":character}
            }),
        )
        .ok()?;
    let contents = &raw["contents"];
    let text = contents.as_str().or_else(|| contents["value"].as_str())?;
    Some(
        text.split("```")
            .skip(1)
            .step_by(2)
            .map(|block| block.split_once('\n').map_or(block, |(_, code)| code))
            .collect::<Vec<_>>()
            .join("\n"),
    )
}

fn param_type(s: &str) -> &str {
    s.split_whitespace()
        .find(|w| {
            !matches!(
                *w,
                "in" | "out"
                    | "inout"
                    | "const"
                    | "uniform"
                    | "precise"
                    | "row_major"
                    | "column_major"
            )
        })
        .unwrap_or("")
}

fn inferred(
    arg: &str,
    vars: &HashMap<String, String>,
    lookup: impl FnOnce(&str) -> Option<String>,
) -> Option<String> {
    if let Some(ty) = vars.get(arg) {
        return Some(ty.clone());
    }
    if matches!(arg, "true" | "false") {
        return Some("bool".into());
    }
    if arg
        .trim_end_matches(['f', 'h', 'u', 'F', 'H', 'U'])
        .parse::<f64>()
        .is_ok()
    {
        return Some("float".into());
    }
    if let Some((ty, _)) = arg.split_once('(') {
        return (arg.ends_with(')') && NUMBER.is_match(ty.trim())).then(|| ty.trim().into());
    }
    if !arg
        .bytes()
        .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'.'))
    {
        return None;
    }
    let field = arg.rsplit('.').next()?;
    // Leave unresolved names open. A synchronous workspace lookup for a
    // misspelled identifier would stall the server on every comma.
    if field.is_empty() || field == arg {
        return None;
    }
    if field.len() <= 4 && field.bytes().all(|b| b"xyzwrgba".contains(&b)) {
        return Some(if field.len() == 1 {
            "float".into()
        } else {
            format!("float{}", field.len())
        });
    }
    lookup(field)
}

// HLSL permits scalar splats and vector truncation. Only reject incompatible
// categories and shapes. Unknown expressions never eliminate an overload.
fn compatible(actual: &str, expected: &str) -> bool {
    if actual == expected || expected.is_empty() {
        return true;
    }
    match (NUMBER.captures(actual), NUMBER.captures(expected)) {
        (Some(a), Some(b)) => {
            a[1].is_empty()
                || &a[1] == "1"
                || a[1] == b[1]
                || (a[1].len() == 1 && b[1].len() <= 1 && a[1] > b[1])
        }
        _ => expected == "T" || expected.starts_with("genType"),
    }
}

enum Resolution {
    Seed(Vec<Overload>),
    Found(Vec<Overload>),
    Absent,
    Backend,
}

// Keep one call site, never a project-wide name cache. Edits before/after the
// argument list or a different per-tab variant invalidate all declarations.
#[derive(Default)]
pub struct Cache {
    headers: headers::Headers,
    miss: Option<(i64, Position, std::time::Instant)>,
    uri: String,
    seq: u64,
    before: String,
    after: String,
    functions: HashMap<String, Resolution>,
    fields: HashMap<String, Option<String>>,
}

impl Cache {
    pub fn recent_miss(&self, doc: &DocState, pos: Position) -> bool {
        self.uri == doc.uri
            && self.seq == doc.context_seq
            && self.miss.is_some_and(|(v, p, t)| {
                v == doc.version && p == pos && t.elapsed().as_millis() < 500
            })
    }
    pub fn remember_miss(&mut self, doc: &DocState, pos: Position) {
        if self.uri == doc.uri && self.seq == doc.context_seq {
            self.miss = Some((doc.version, pos, std::time::Instant::now()));
        }
    }

    pub fn invalidate(&mut self, uri: &str, path: &std::path::Path, reset: bool) {
        if self.uri == uri {
            self.miss = None;
        }
        if reset && self.headers.owner_is(uri) {
            self.headers = Default::default();
        }
        if self.headers.invalidate(path) || (reset && self.uri == uri) {
            let headers = std::mem::take(&mut self.headers);
            *self = Self {
                headers,
                ..Self::default()
            };
        }
    }
    pub fn forget_call(&mut self, uri: &str) {
        if self.uri == uri {
            self.functions.clear();
            self.fields.clear();
            self.miss = None;
        }
    }

    fn select(&mut self, uri: &str, seq: u64, before: &str, after: &str) {
        if self.uri != uri || self.seq != seq || self.before != before || self.after != after {
            *self = Self {
                headers: std::mem::take(&mut self.headers),
                uri: uri.to_owned(),
                seq,
                before: before.to_owned(),
                after: after.to_owned(),
                ..Self::default()
            };
        }
    }

    // Completion already paid for a semantic query. Reuse its HLSL declarations
    // for the first frame immediately after accepting foo($0).
    pub fn seed(&mut self, doc: &DocState, pos: Position, result: &Value) {
        let src = &doc.projection.projected_text;
        let end = utf16_pos_to_byte_offset(src, pos.line as usize, pos.character as usize);
        let before = src[..end].trim_end_matches(|c: char| c.is_ascii_alphanumeric() || c == '_');
        let Some(items) = result["items"].as_array() else {
            return;
        };
        if src[end..].trim_start().starts_with('(') {
            return;
        }
        // An argument completion must not evict the enclosing call's declarations.
        if self.uri == doc.uri
            && self.seq == doc.context_seq
            && before.starts_with(&self.before)
            && src[end..].ends_with(&self.after)
        {
            let inside = &before[self.before.len()..];
            if inside.contains('(') {
                if inside.ends_with('.') {
                    let base = inside
                        .rsplit(|c: char| !c.is_ascii_alphanumeric() && c != '_' && c != '.')
                        .next()
                        .unwrap_or("");
                    self.fields.clear();
                    for item in items.iter().filter(|i| i["kind"] == 5).take(32) {
                        if let (Some(name), Some(ty)) = (
                            item["label"].as_str(),
                            item.pointer("/labelDetails/description")
                                .and_then(Value::as_str),
                        ) {
                            if ty.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_')
                                && !ty.is_empty()
                            {
                                self.fields
                                    .insert(format!("{base}{name}"), Some(ty.to_owned()));
                            }
                        }
                    }
                }
                return;
            }
        }
        for item in items.iter().filter(|i| i["kind"] == 3).take(32) {
            let (Some(name), Some(code)) = (
                item["label"].as_str(),
                item.pointer("/documentation/value").and_then(Value::as_str),
            ) else {
                continue;
            };
            let Some(code) = code
                .strip_prefix("```hlsl\n")
                .and_then(|s| s.split("```").next())
            else {
                continue;
            };
            let overloads = declarations(code, name);
            if !overloads.is_empty() {
                self.select(&doc.uri, doc.context_seq, before, &src[end..]);
                if self.functions.len() < 32
                    && !matches!(self.functions.get(name), Some(Resolution::Found(_)))
                {
                    self.functions
                        .insert(name.to_owned(), Resolution::Seed(overloads));
                }
            }
        }
    }
}

// Do not turn a typo into two blocking backend requests. Preserve fallback
// for methods, constructors, intrinsics, macros and explicit invocations.
fn plain_unknown(call: &Call<'_>, src: &str, end: usize) -> bool {
    !crate::semantic::is_hlsl_intrinsic(call.name)
        && !NUMBER.is_match(call.name)
        && !src[..call.start].trim_end().ends_with('.')
        && !src[..call.start].contains(call.name)
        && !src[end..].contains(call.name)
}

pub fn help(
    doc: &DocState,
    pos: Position,
    worker: &mut Option<OwnselfWorker>,
    cache: &mut Cache,
    index: &ShaderIndex,
    ws: Option<&UnityWorkspace>,
    automatic: bool,
) -> Option<Value> {
    cache.miss = None;
    let line = pos.line as usize;
    if !doc.projection.active_lines.get(line).copied()? {
        return None;
    }
    let src = &doc.projection.projected_text;
    if doc.is_shaderlab() {
        let lines: Vec<_> = doc.text.split('\n').take(line + 1).collect();
        if !crate::semantic::compute_hlsl_block_mask(&lines, true)
            .get(line)
            .copied()?
        {
            return None;
        }
    }
    let end = utf16_pos_to_byte_offset(src, line, pos.character as usize);
    let prefix = clean(&src[..end]);
    let call = call_at(&prefix)?;
    // A short name alone cannot key namespace overloads. Ask the selected
    // preprocessed program before consulting the document-wide header cache.
    let callee_end = call.start + call.name.len();
    let qualified = prefix[..call.start].ends_with("::");
    if qualified || (!automatic && doc.context_at(pos).is_some()) {
        let pre = &src[..callee_end];
        let at = Position {
            line: pre.bytes().filter(|&b| b == b'\n').count() as u32,
            character: pre.rsplit('\n').next()?.encode_utf16().count() as u32,
        };
        let name = prefix[..callee_end]
            .rsplit(|c:char| !c.is_ascii_alphanumeric() && c!='_' && c!=':')
            .next()?;
        if let Some(raw) = worker.as_mut().and_then(|w|w.program(doc,at,"overloads",None)) {
            let items = declarations(raw["contents"]["value"].as_str()?,name);
            if !items.is_empty() {
                return format_signatures(&call,&prefix,&items,&mut HashMap::new(),worker,doc);
            }
        }
        if qualified {return Some(Value::Null);}
    }
    let after = src[end..].strip_prefix(')').unwrap_or(&src[end..]);
    cache.select(&doc.uri, doc.context_seq, &src[..call.start], after);
    let unresolved = match cache.functions.get(call.name) {
        Some(Resolution::Found(_)) => None,
        Some(Resolution::Absent) if automatic => return Some(Value::Null),
        Some(Resolution::Backend) if automatic => return None,
        _ => Some(match cache.functions.remove(call.name) {
            Some(Resolution::Seed(items)) => items,
            _ => Vec::new(),
        }),
    };
    if let Some(mut items) = unresolved {
        if cache.functions.len() >= 32 {
            cache.functions.clear();
        }
        let mut lookup = headers::Lookup::default();

        if items.len() < 2 {
            let local = declarations(&clean(src), call.name);
            if !local.is_empty() {
                items = local;
            } else if let Some(ws) = ws {
                lookup = cache.headers.collect(ws, index, doc, call.name);
                if !lookup.declarations.is_empty() {
                    let mut seen = HashSet::new();
                    items = lookup
                        .declarations
                        .into_iter()
                        .filter(|o| seen.insert(o.label.clone()))
                        .collect();
                }
            }
        }
        if items.is_empty()
            && automatic
            && ws.is_some()
            && !lookup.uncertain
            && plain_unknown(&call, src, end)
        {
            cache
                .functions
                .insert(call.name.to_owned(), Resolution::Absent);
            return Some(Value::Null);
        }
        if items.is_empty() {
            items = hover(worker, doc, call.start)
                .map(|s| declarations(&s, call.name))
                .unwrap_or_default();
        }
        if items.is_empty() {
            let sig = match call.name {
                "lerp" => "T lerp(T x, T y, T s)",
                "clamp" => "T clamp(T x, T min, T max)",
                "smoothstep" => "T smoothstep(T min, T max, T x)",
                "dot" => "float dot(T x, T y)",
                "normalize" => "T normalize(T x)",
                "saturate" => "T saturate(T x)",
                "cross" => "float3 cross(float3 x, float3 y)",
                _ => "",
            };
            if !sig.is_empty() {
                items = declarations(sig, call.name);
            }
        }
        let resolution = if items.is_empty() {
            Resolution::Backend
        } else {
            Resolution::Found(items)
        };
        cache.functions.insert(call.name.to_owned(), resolution);
    }
    let Resolution::Found(overloads) = cache.functions.get(call.name)? else {
        return None;
    };
    format_signatures(&call, &prefix, overloads, &mut cache.fields, worker, doc)
}

// Resolve argument types lazily. The declaration cache stays immutable while
// the short-lived list of compatible candidates shrinks.
fn format_signatures(
    call: &Call<'_>,
    prefix: &str,
    overloads: &[Overload],
    fields: &mut HashMap<String, Option<String>>,
    worker: &mut Option<OwnselfWorker>,
    doc: &DocState,
) -> Option<Value> {
    let active = call.args.len() - 1;
    let mut overloads: Vec<_> = overloads.iter().collect();
    overloads.retain(|o| o.params.len() > active || (active == 0 && call.args[0].is_empty()));
    let vars = std::cell::LazyCell::new(|| crate::completion::signature_vars(prefix));
    for (i, arg) in call.args[..active].iter().enumerate() {
        if overloads.len() < 2 {
            break;
        }
        let first = param_type(&overloads[0].params[i]);
        if overloads.iter().all(|o| param_type(&o.params[i]) == first) {
            continue;
        }
        let ty = inferred(arg, &vars, |field| {
            let at = field.as_ptr() as usize - prefix.as_ptr() as usize;
            if fields.len() >= 32 {
                fields.clear();
            }
            fields
                .entry(arg.to_string())
                .or_insert_with(|| {
                    let code = hover(worker, doc, at)?;
                    let words = code.split_whitespace();
                    words
                        .clone()
                        .zip(words.skip(1))
                        .find_map(|(ty, name)| (name == field).then(|| ty.to_owned()))
                })
                .clone()
        });
        if let Some(ty) = ty {
            overloads.retain(|o| compatible(&ty, param_type(&o.params[i])));
        }
    }
    if overloads.is_empty() {
        return None;
    }
    let items: Vec<_> = overloads
        .into_iter()
        .map(|o| {
            let mut offset = o.label.split_once('(').unwrap().0.encode_utf16().count() + 1;
            let params: Vec<_> = o
                .params
                .iter()
                .map(|p| {
                    let start = offset;
                    let end = start + p.encode_utf16().count();
                    offset = end + 2;
                    json!({"label":[start,end]})
                })
                .collect();
            json!({"label":o.label,"parameters":params,"activeParameter":active})
        })
        .collect();
    Some(json!({"signatures":items,"activeParameter":active,"activeSignature":0}))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ignores_comments_and_nested_commas() {
        let text = clean("/*😀*/ outer(half3(1,2,3), // ) ,\n a[f(1,2)], ");
        let call = call_at(&text).unwrap();
        assert_eq!(call.name, "outer");
        assert_eq!(call.args, ["half3(1,2,3)", "a[f(1,2)]", ""]);
        assert_eq!(call_at("outer(inner(").unwrap().name, "inner");
        assert!(call_at("outer(inner())").is_none());
    }

    #[test]
    fn collects_multiline_overloads_without_calls_or_duplicates() {
        let code = "float f(in float3 x,\n out half y); float f(in float3 x, out half y) {}
                    float f(Texture2D<float4> tex) {} return f(a, b);";
        let items = declarations(code, "f");
        assert_eq!(items.len(), 2);
        assert_eq!(param_type(&items[0].params[0]), "float3");
        assert_eq!(items[1].params, ["Texture2D<float4> tex"]);
    }

    #[test]
    fn retains_conversions_and_unknown_expressions() {
        let vars = HashMap::from([("b".to_owned(), "BRDFData".to_owned())]);
        let ty = |arg| inferred(arg, &vars, |_| None);
        assert!(!compatible(&ty("b").unwrap(), "half3"));
        assert!(compatible(&ty("v.xyz").unwrap(), "half3"));
        assert!(compatible(&ty("1.0h").unwrap(), "float4"));
        assert!(ty("a * b").is_none());
    }

    #[test]
    fn completion_preserves_edits_and_never_writes_parameter_names() {
        let mut result = json!({"items":[
            {"kind":3,"label":"foo","textEdit":{"newText":"foo","range":{}}},
            {"kind":3,"label":"bar","labelDetails":{"detail":"( )"}},
            {"kind":6,"label":"local"}]});
        crate::completion::call_snippets(
            &mut result,
            "fo",
            Position {
                line: 0,
                character: 2,
            },
        );
        assert_eq!(result["items"][0]["textEdit"]["newText"], "foo($0)");
        assert_eq!(result["items"][1]["insertText"], "bar()$0");
        assert!(result["items"][2].get("insertText").is_none());
    }
}

#[cfg(test)]
#[test]
fn invalidates_cached_types_on_context_or_source_change() {
    let mut cache = Cache::default();
    cache.select("a", 1, "before", "after");
    for (seq, before, after) in [
        (2, "before", "after"),
        (2, "changed", "after"),
        (2, "changed", "new"),
    ] {
        cache.fields.insert("x".into(), Some("float".into()));
        cache.select("a", seq, before, after);
        assert!(cache.fields.is_empty());
    }
}

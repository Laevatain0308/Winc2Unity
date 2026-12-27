use crate::preprocessor::ProjectionResult;
use crate::protocol::{canonicalize_uri, Position};
use crate::shaderlab::ShaderContext;
use serde_json::{json, Value};
use std::collections::HashSet;
use std::path::Path;

/// Legend aligned 1:1 with Winc's `token_kind()` mapping and the Rider ShaderLab/HLSL theme:
/// - `type`           -> TokenKind::Type           (#4EC9B0)  [MUST NOT carry `defaultLibrary`!]
/// - `parameter`      -> TokenKind::Parameter      (#9CDCFE)
/// - `variable`       -> TokenKind::Variable       (#9CDCFE)
/// - `property`       -> TokenKind::Property       (#DCDCDC)
/// - `field`          -> TokenKind::Field          (#DDA0DD)
/// - `function`       -> TokenKind::Function       (#DCDCA9)
/// - `builtinType`    -> TokenKind::Builtin        (#ADD8E6)
/// - `macro`          -> TokenKind::Macro          (#F0F7D4)
/// - `keyword`        -> TokenKind::Keyword        (#569CD6)
/// - `controlKeyword` -> TokenKind::ControlKeyword (#D8A0DF)
/// - `attribute`      -> TokenKind::Attribute      (#DCDCDC)
pub const TOKEN_TYPES: &[&str] = &[
    "namespace",      // 0
    "type",           // 1
    "parameter",      // 2
    "variable",       // 3
    "property",       // 4
    "field",          // 5
    "function",       // 6
    "builtinType",    // 7
    "macro",          // 8
    "keyword",        // 9
    "attribute",      // 10
    "comment",        // 11
    "controlKeyword", // 12
];

pub const TOKEN_MODIFIERS: &[&str] = &["declaration", "readonly", "deprecated", "defaultLibrary"];

const TYPE_TYPE: u32 = 1;
const TYPE_PARAMETER: u32 = 2;
const TYPE_VARIABLE: u32 = 3;
const TYPE_FIELD: u32 = 5;
const TYPE_FUNCTION: u32 = 6;
const TYPE_BUILTIN: u32 = 7;
const MOD_DECLARATION: u32 = 1 << 0;
const MOD_DEFAULT_LIBRARY: u32 = 1 << 3;

/// Scalar keywords colored as `keyword` (#569CD6) in `unity-hlsl.syntax`.
const SCALAR_KEYWORDS: &[&str] = &["void", "bool", "int", "uint", "dword", "float", "double"];

/// Built-in HLSL intrinsics colored as `builtin` (#ADD8E6) in `unity-hlsl.syntax`.
/// Strictly sorted in ASCII byte order for O(log N) binary search!
pub const HLSL_INTRINSICS: &[&str] = &[
    "AllMemoryBarrier",
    "AllMemoryBarrierWithGroupSync",
    "DeviceMemoryBarrier",
    "DeviceMemoryBarrierWithGroupSync",
    "GroupMemoryBarrier",
    "GroupMemoryBarrierWithGroupSync",
    "InterlockedAdd",
    "InterlockedAnd",
    "InterlockedCompareExchange",
    "InterlockedCompareStore",
    "InterlockedExchange",
    "InterlockedMax",
    "InterlockedMin",
    "InterlockedOr",
    "InterlockedXor",
    "abs",
    "acos",
    "all",
    "any",
    "asdouble",
    "asfloat",
    "asin",
    "asint",
    "asuint",
    "atan",
    "atan2",
    "ceil",
    "clamp",
    "clip",
    "cos",
    "cosh",
    "countbits",
    "cross",
    "ddx",
    "ddx_coarse",
    "ddx_fine",
    "ddy",
    "ddy_coarse",
    "ddy_fine",
    "degrees",
    "determinant",
    "distance",
    "dot",
    "dst",
    "exp",
    "exp2",
    "f16tof32",
    "f32tof16",
    "faceforward",
    "firstbithigh",
    "firstbitlow",
    "floor",
    "fma",
    "fmod",
    "frac",
    "frexp",
    "fwidth",
    "isfinite",
    "isinf",
    "isnan",
    "ldexp",
    "length",
    "lerp",
    "lit",
    "log",
    "log10",
    "log2",
    "mad",
    "max",
    "min",
    "modf",
    "mul",
    "noise",
    "normalize",
    "pow",
    "radians",
    "rcp",
    "reflect",
    "refract",
    "reversebits",
    "round",
    "rsqrt",
    "saturate",
    "sign",
    "sin",
    "sincos",
    "sinh",
    "smoothstep",
    "sqrt",
    "step",
    "tan",
    "tanh",
    "tex1D",
    "tex2D",
    "tex2Dbias",
    "tex2Dgrad",
    "tex2Dlod",
    "tex2Dproj",
    "tex3D",
    "texCUBE",
    "texCUBElod",
    "transpose",
    "trunc",
];

#[inline]
pub fn is_hlsl_intrinsic(tok: &str) -> bool {
    HLSL_INTRINSICS.binary_search(&tok).is_ok()
}

/// Fast check: does a `.shader` file contain any actual non-directive, non-comment HLSL code
/// inside its `HLSLPROGRAM`/`CGPROGRAM`/`HLSLINCLUDE`/`CGINCLUDE` blocks?
/// Pure-shell `.shader` files (e.g. URP `Lit.shader` with only `#pragma` and `#include`)
/// always produce zero post-processed semantic tokens, so we can skip waiting on `ownself`.
pub fn has_inline_hlsl_code(text: &str, is_shaderlab: bool) -> bool {
    if !is_shaderlab {
        return true;
    }
    let mut in_hlsl = false;
    let mut in_block_comment = false;
    for raw in text.split('\n') {
        let line = raw.strip_suffix('\r').unwrap_or(raw);
        let trimmed = line.split("//").next().unwrap_or("").trim();
        if !in_block_comment {
            if matches!(
                trimmed,
                "HLSLPROGRAM" | "CGPROGRAM" | "HLSLINCLUDE" | "CGINCLUDE"
            ) {
                in_hlsl = true;
                continue;
            }
            if matches!(trimmed, "ENDHLSL" | "ENDCG") {
                in_hlsl = false;
                continue;
            }
        }
        if !in_hlsl {
            continue;
        }
        // Scan characters outside block comments
        let bytes = line.as_bytes();
        let mut i = 0;
        let mut first_code_byte: Option<u8> = None;
        while i < bytes.len() {
            if in_block_comment {
                if i + 1 < bytes.len() && bytes[i] == b'*' && bytes[i + 1] == b'/' {
                    in_block_comment = false;
                    i += 2;
                } else {
                    i += 1;
                }
                continue;
            }
            if i + 1 < bytes.len() && bytes[i] == b'/' && bytes[i + 1] == b'/' {
                break;
            }
            if i + 1 < bytes.len() && bytes[i] == b'/' && bytes[i + 1] == b'*' {
                in_block_comment = true;
                i += 2;
                continue;
            }
            let b = bytes[i];
            if !b.is_ascii_whitespace() {
                first_code_byte = Some(b);
                break;
            }
            i += 1;
        }
        if let Some(b) = first_code_byte {
            if b != b'#' {
                return true;
            }
        }
    }
    false
}

fn is_unity_control_macro(tok: &str) -> bool {
    if tok.starts_with("UNITY_")
        || tok == "CBUFFER_START"
        || tok == "CBUFFER_END"
        || tok == "TRANSFORM_TEX"
        || tok == "DECLARE_LIGHTMAP_OR_SH"
        || tok == "OUTPUT_LIGHTMAP_UV"
        || tok == "OUTPUT_SH"
        || tok == "SAMPLE_GI"
        || tok == "SAMPLER"
        || tok == "SAMPLER_CMP"
        || tok == "SAMPLER_PARAM"
        || tok == "SAMPLER_ARGS"
    {
        return true;
    }
    if tok.starts_with("TEXTURE2D")
        || tok.starts_with("TEXTURE3D")
        || tok.starts_with("TEXTURECUBE")
        || tok.starts_with("RW_TEXTURE2D")
        || tok.starts_with("RW_TEXTURE3D")
        || tok.starts_with("SAMPLE_TEXTURE")
        || tok.starts_with("LOAD_TEXTURE")
        || tok.starts_with("GATHER_") && tok.contains("TEXTURE")
    {
        return true;
    }
    false
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct AbsToken {
    line: u32,
    start_char: u32,
    length: u32,
    token_type: u32,
    modifiers: u32,
}

pub fn semantic_tokens_legend() -> Value {
    json!({
        "tokenTypes": TOKEN_TYPES,
        "tokenModifiers": TOKEN_MODIFIERS,
    })
}

/// Process raw semantic tokens from `ownself` while strictly preserving the tuned
/// `shaderlab.syntax` / `unity-hlsl.syntax` + `rider-csharp` palette:
/// - Strip `defaultLibrary` from `type` and `variable` because Winc remaps
///   `(Type | Variable) + defaultLibrary` -> `TokenKind::Builtin` (#ADD8E6), which would
///   break `#4EC9B0` green on `float4`/`half4`!
/// - Color Unity core macros (`UNITY_VERTEX_INPUT_INSTANCE_ID`, `TEXTURE2D`, `SAMPLER`, ...)
///   as `controlKeyword` (#D8A0DF, matching `shader_feature_local`).
/// - Remap struct fields & `.member` accesses to `field` (#DDA0DD).
/// - Remap HLSL intrinsics to `builtinType` (#ADD8E6) and user/URP functions to `function` (#DCDCA9).
/// - Drop all tokens inside inactive branches (dimmed via `textDocument/inactiveRegions`).
pub fn postprocess_semantic_tokens(
    raw_result: &Value,
    backend_types: &[String],
    backend_mods: &[String],
    original_text: &str,
    projection: &ProjectionResult,
    is_shaderlab: bool,
) -> Value {
    let lines: Vec<&str> = original_text.split('\n').collect();
    let comment_spans = compute_comment_spans(&lines);
    let hlsl_mask = compute_hlsl_block_mask(&lines, is_shaderlab);

    let mod_map: Vec<u32> = backend_mods
        .iter()
        .map(|m| {
            TOKEN_MODIFIERS
                .iter()
                .position(|&k| k == m.as_str())
                .map(|i| 1u32 << i)
                .unwrap_or(0)
        })
        .collect();

    let mut tokens: Vec<AbsToken> = Vec::new();
    if let Some(arr) = raw_result.get("data").and_then(Value::as_array) {
        let mut cur_line = 0u32;
        let mut cur_char = 0u32;
        let mut i = 0;
        while i + 4 < arr.len() {
            let dl = arr[i].as_u64().unwrap_or(0) as u32;
            let dc = arr[i + 1].as_u64().unwrap_or(0) as u32;
            let len = arr[i + 2].as_u64().unwrap_or(0) as u32;
            let raw_ty = arr[i + 3].as_u64().unwrap_or(0) as usize;
            let raw_mod = arr[i + 4].as_u64().unwrap_or(0) as u32;
            i += 5;

            cur_line += dl;
            if dl > 0 {
                cur_char = dc;
            } else {
                cur_char += dc;
            }

            let line_idx = cur_line as usize;
            if line_idx >= lines.len() || len == 0 {
                continue;
            }
            if !projection.active_lines.get(line_idx).copied().unwrap_or(true) {
                continue;
            }
            if !hlsl_mask[line_idx] {
                continue;
            }

            let line = lines[line_idx].strip_suffix('\r').unwrap_or(lines[line_idx]);
            if line.trim_start().starts_with('#') {
                continue;
            }

            let Some(raw_type_name) = backend_types.get(raw_ty).map(|s| s.as_str()) else {
                continue;
            };
            let Some((tok_text, prev_non_ws_char)) = slice_utf16_with_prev(line, cur_char, len)
            else {
                continue;
            };

            let mut mapped_mod = 0u32;
            for (bit, &mask) in mod_map.iter().enumerate() {
                if (raw_mod & (1 << bit)) != 0 {
                    mapped_mod |= mask;
                }
            }

            // Leave Unity structural/texture/instancing macros on `.syntax` (`property` #DCDCDC)
            if is_unity_control_macro(tok_text) {
                continue;
            }

            let is_intrinsic = is_hlsl_intrinsic(tok_text);
            let is_all_caps_macro = tok_text.len() >= 3
                && tok_text
                    .bytes()
                    .all(|b| b.is_ascii_uppercase() || b.is_ascii_digit() || b == b'_')
                && tok_text.as_bytes()[0].is_ascii_uppercase();

            let mapped_ty = match raw_type_name {
                "keyword" | "modifier" | "macro" | "namespace" => continue,
                "comment" => {
                    let is_real_comment = comment_spans
                        .get(line_idx)
                        .map(|spans| spans.iter().any(|&(s, e)| cur_char >= s && cur_char < e))
                        .unwrap_or(false);
                    if is_real_comment {
                        continue;
                    }
                    if !is_intrinsic && looks_like_struct_field_decl(line, cur_char, len) {
                        mapped_mod |= MOD_DECLARATION;
                        TYPE_FIELD
                    } else {
                        continue;
                    }
                }
                "struct" => {
                    mapped_mod &= !MOD_DEFAULT_LIBRARY;
                    TYPE_TYPE
                }
                "type" => {
                    if SCALAR_KEYWORDS.contains(&tok_text) {
                        continue;
                    }
                    // Strip `defaultLibrary` so Winc keeps `TokenKind::Type` (#4EC9B0) instead of
                    // demoting `float4`/`half4` to `TokenKind::Builtin` (#ADD8E6)!
                    mapped_mod &= !MOD_DEFAULT_LIBRARY;
                    TYPE_TYPE
                }
                "function" => {
                    if (mapped_mod & MOD_DEFAULT_LIBRARY) != 0 || is_intrinsic {
                        TYPE_BUILTIN
                    } else {
                        TYPE_FUNCTION
                    }
                }
                "property" => {
                    if is_intrinsic || is_all_caps_macro {
                        continue;
                    }
                    if tok_text.starts_with('_') && prev_non_ws_char != Some('.') {
                        continue;
                    }
                    TYPE_FIELD
                }
                "parameter" => {
                    if tok_text.starts_with('_') || is_all_caps_macro {
                        continue;
                    }
                    mapped_mod &= !MOD_DEFAULT_LIBRARY;
                    TYPE_PARAMETER
                }
                "variable" => {
                    if tok_text.starts_with('_')
                        || tok_text.starts_with("sampler_")
                        || is_all_caps_macro
                    {
                        continue;
                    }
                    mapped_mod &= !MOD_DEFAULT_LIBRARY;
                    TYPE_VARIABLE
                }
                _ => continue,
            };

            tokens.push(AbsToken {
                line: cur_line,
                start_char: cur_char,
                length: len,
                token_type: mapped_ty,
                modifiers: mapped_mod,
            });
        }
    }

    tokens.sort_by(|a, b| {
        a.line
            .cmp(&b.line)
            .then(a.start_char.cmp(&b.start_char))
            .then(a.token_type.cmp(&b.token_type))
    });
    let mut deduped: Vec<AbsToken> = Vec::with_capacity(tokens.len());
    for tok in tokens {
        if let Some(last) = deduped.last() {
            if last.line == tok.line && tok.start_char < last.start_char + last.length {
                continue;
            }
        }
        deduped.push(tok);
    }

    let mut data: Vec<u32> = Vec::with_capacity(deduped.len() * 5);
    let mut prev_line = 0u32;
    let mut prev_char = 0u32;
    for tok in deduped {
        let dl = tok.line - prev_line;
        let dc = if dl == 0 {
            tok.start_char - prev_char
        } else {
            tok.start_char
        };
        data.push(dl);
        data.push(dc);
        data.push(tok.length);
        data.push(tok.token_type);
        data.push(tok.modifiers);
        prev_line = tok.line;
        prev_char = tok.start_char;
    }

    json!({ "data": data })
}

pub fn filter_definitions(raw: Value, doc_uri: &str, projection: &ProjectionResult) -> Value {
    let canon_doc = canonicalize_uri(doc_uri);
    let keep_loc = |loc: &Value| -> bool {
        let uri = loc
            .get("uri")
            .or_else(|| loc.get("targetUri"))
            .and_then(Value::as_str);
        let line = loc
            .pointer("/range/start/line")
            .or_else(|| loc.pointer("/targetSelectionRange/start/line"))
            .and_then(Value::as_u64)
            .map(|v| v as usize);
        if let (Some(u), Some(l)) = (uri, line) {
            if canonicalize_uri(u) == canon_doc {
                return projection.active_lines.get(l).copied().unwrap_or(true);
            }
        }
        true
    };

    match raw {
        Value::Array(items) => {
            let filtered: Vec<Value> = items.into_iter().filter(keep_loc).collect();
            if filtered.is_empty() {
                Value::Null
            } else {
                Value::Array(filtered)
            }
        }
        Value::Object(_) => {
            if keep_loc(&raw) {
                raw
            } else {
                Value::Null
            }
        }
        other => other,
    }
}

/// Format all ShaderLab / HLSL hover responses into a single clean, syntax-highlighted
/// Markdown card using Winc's built-in `hlsl` fence (ensuring colored syntax highlighting!),
/// Unity `Packages/...` / `Assets/...` source links, and deduplicated multi-API macro blocks.
pub fn format_shader_hover(
    raw: Value,
    original_text: &str,
    pos: Position,
    is_shaderlab: bool,
    workspace_root: Option<&Path>,
    context: Option<&ShaderContext>,
    enabled_keywords: &HashSet<String>,
) -> Value {
    let word_at_cursor = extract_word_at(original_text, pos);

    if raw.is_null() {
        if let Some(word) = word_at_cursor {
            if let Some(ctx) = context {
                let all_kws = ctx.all_keywords();
                if all_kws.iter().any(|k| k == &word) {
                    let is_on = enabled_keywords.contains(&word);
                    let state = if is_on { "Enabled" } else { "Disabled" };
                    let directive = ctx
                        .keyword_groups
                        .iter()
                        .find(|g| g.keywords.iter().any(|k| k == &word))
                        .map(|g| format!("#pragma {} {}", g.directive, g.keywords.join(" ")))
                        .unwrap_or_else(|| format!("#pragma shader_feature {word}"));
                    let md = build_hover_card(
                        "hlsl",
                        &format!("Shader Keyword · {state}"),
                        &directive,
                        Some(&format!("Active pass context: `{}`.", ctx.label)),
                        &[],
                    );
                    return json!({
                        "contents": { "kind": "markdown", "value": md }
                    });
                }
            }
        }
        return Value::Null;
    }

    let Value::Object(mut obj) = raw else {
        return raw;
    };
    let raw_val = match obj.get("contents") {
        Some(Value::String(s)) => s.clone(),
        Some(Value::Object(m)) => m
            .get("value")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string(),
        _ => return Value::Object(obj),
    };
    if raw_val.trim().is_empty() {
        return Value::Null;
    }

    let formatted = normalize_hover_markdown(
        &raw_val,
        word_at_cursor.as_deref(),
        original_text,
        pos,
        is_shaderlab,
        workspace_root,
    );
    obj.insert(
        "contents".into(),
        json!({
            "kind": "markdown",
            "value": formatted,
        }),
    );
    Value::Object(obj)
}

fn build_hover_card(
    lang: &str,
    header_comment: &str,
    declaration: &str,
    summary: Option<&str>,
    footer_lines: &[String],
) -> String {
    let mut sections: Vec<String> = Vec::new();
    let code = if header_comment.is_empty() {
        format!("```{lang}\n{declaration}\n```")
    } else {
        format!("```{lang}\n// {header_comment}\n{declaration}\n```")
    };
    sections.push(code);

    if let Some(s) = summary {
        let s = s.trim();
        if !s.is_empty() {
            sections.push(s.to_string());
        }
    }
    if !footer_lines.is_empty() {
        sections.push(footer_lines.join("\n\n"));
    }
    sections.join("\n\n---\n\n")
}

/// Convert an absolute `file:///...` URI or filesystem path into Unity's canonical display path:
/// - `.../Library/PackageCache/<pkg>@<hash>/<rel>` -> `Packages/<pkg>/<rel>`
/// - `.../Packages/<pkg>/<rel>`                    -> `Packages/<pkg>/<rel>`
/// - `<workspace_root>/Assets/<rel>`               -> `Assets/<rel>`
pub fn format_unity_source_path(uri_or_path: &str, workspace_root: Option<&Path>) -> (String, String) {
    let raw = uri_or_path.trim();
    let link_uri = if raw.starts_with("file://") {
        raw.to_string()
    } else if raw.starts_with('/') {
        format!("file://{raw}")
    } else {
        raw.to_string()
    };

    let path_str = if let Some(stripped) = raw.strip_prefix("file://") {
        url::Url::parse(raw)
            .ok()
            .and_then(|u| u.to_file_path().ok())
            .map(|p| p.to_string_lossy().replace('\\', "/"))
            .unwrap_or_else(|| stripped.to_string())
    } else {
        raw.replace('\\', "/")
    };

    // 1. Library/PackageCache/<pkg>@<ver_or_hash>/<rel> -> Packages/<pkg>/<rel>
    if let Some(idx) = path_str.find("/Library/PackageCache/") {
        let after = &path_str[idx + "/Library/PackageCache/".len()..];
        if let Some((pkg_dir, rel)) = after.split_once('/') {
            let pkg = pkg_dir.split('@').next().unwrap_or(pkg_dir);
            return (format!("Packages/{pkg}/{rel}"), link_uri);
        }
    }

    // 2. Local /Packages/<pkg>/<rel> -> Packages/<pkg>/<rel>
    if let Some(idx) = path_str.find("/Packages/") {
        return (path_str[idx + 1..].to_string(), link_uri);
    }

    // 3. Project root relative (`Assets/...`)
    if let Some(root) = workspace_root {
        let root_str = root.to_string_lossy().replace('\\', "/");
        if let Some(rel) = path_str.strip_prefix(&root_str) {
            let rel = rel.trim_start_matches('/');
            if !rel.is_empty() {
                return (rel.to_string(), link_uri);
            }
        }
    }
    if let Some(idx) = path_str.find("/Assets/") {
        return (path_str[idx + 1..].to_string(), link_uri);
    }

    // 4. Unity CGIncludes
    if let Some(idx) = path_str.find("/CGIncludes/") {
        return (path_str[idx + 1..].to_string(), link_uri);
    }

    (path_str, link_uri)
}

struct HoverBlock {
    code: String,
    source_uri: Option<String>,
}

fn parse_multi_blocks(raw: &str) -> (Vec<HoverBlock>, Vec<String>, Option<String>, Option<String>) {
    let mut blocks: Vec<HoverBlock> = Vec::new();
    let mut doc_lines: Vec<String> = Vec::new();
    let mut ref_url: Option<String> = None;
    let mut intrinsic_name: Option<String> = None;

    let mut rest = raw;
    let mut current_code: Option<String> = None;

    // Split sequentially across all fenced code blocks
    while let Some(open_idx) = rest.find("```") {
        let before = &rest[..open_idx];
        process_outside_text(
            before,
            &mut current_code,
            &mut blocks,
            &mut doc_lines,
            &mut ref_url,
            &mut intrinsic_name,
        );
        let after_open = &rest[open_idx + 3..];
        let Some(first_nl) = after_open.find('\n') else {
            break;
        };
        let body_start = &after_open[first_nl + 1..];
        let Some(close_idx) = body_start.find("```") else {
            break;
        };
        let code_text = body_start[..close_idx].trim().to_string();
        if let Some(prev) = current_code.take() {
            blocks.push(HoverBlock {
                code: prev,
                source_uri: None,
            });
        }
        current_code = Some(code_text);
        rest = &body_start[close_idx + 3..];
    }

    process_outside_text(
        rest,
        &mut current_code,
        &mut blocks,
        &mut doc_lines,
        &mut ref_url,
        &mut intrinsic_name,
    );
    if let Some(prev) = current_code.take() {
        blocks.push(HoverBlock {
            code: prev,
            source_uri: None,
        });
    }

    (blocks, doc_lines, ref_url, intrinsic_name)
}

fn process_outside_text(
    text: &str,
    current_code: &mut Option<String>,
    blocks: &mut Vec<HoverBlock>,
    doc_lines: &mut Vec<String>,
    ref_url: &mut Option<String>,
    intrinsic_name: &mut Option<String>,
) {
    let mut expecting_source_uri = false;
    for raw_line in text.lines() {
        let l = raw_line.trim();
        if l.is_empty() || l == "---" {
            continue;
        }
        if let Some(after_src) = l.strip_prefix("Source:") {
            let candidate = after_src.trim();
            if candidate.is_empty() {
                expecting_source_uri = true;
            } else if let Some(code) = current_code.take() {
                blocks.push(HoverBlock {
                    code,
                    source_uri: Some(candidate.to_string()),
                });
            }
            continue;
        }
        if expecting_source_uri {
            expecting_source_uri = false;
            if let Some(code) = current_code.take() {
                blocks.push(HoverBlock {
                    code,
                    source_uri: Some(l.to_string()),
                });
                continue;
            }
        }
        let low = l.to_ascii_lowercase();
        if low.contains("no variant")
            || low.contains("variant not selected")
            || l.contains("未选择变体")
            || low.starts_with("documentation by written call spelling only")
            || low.starts_with("unseen declarations or macros may shadow")
            || low.starts_with("potential physical written declarations")
        {
            continue;
        }
        if let Some(after) = l.strip_prefix("Possible HLSL intrinsic:") {
            *intrinsic_name = Some(after.trim().trim_matches('`').to_string());
            continue;
        }
        if l.starts_with("https://") || l.starts_with("http://") {
            *ref_url = Some(l.to_string());
            continue;
        }
        doc_lines.push(l.to_string());
    }
}

fn api_backend_rank(source_display: &str) -> u8 {
    if source_display.contains("/API/D3D11.") {
        0
    } else if source_display.contains("/API/Metal.") {
        1
    } else if source_display.contains("/API/Vulkan.") {
        2
    } else if source_display.contains("/API/") {
        3
    } else {
        4
    }
}

fn short_api_label(source_display: &str) -> Option<&str> {
    let idx = source_display.find("/API/")?;
    let file = &source_display[idx + "/API/".len()..];
    Some(file.split('.').next().unwrap_or(file))
}

fn normalize_hover_markdown(
    raw: &str,
    cursor_word: Option<&str>,
    original_text: &str,
    pos: Position,
    is_shaderlab: bool,
    workspace_root: Option<&Path>,
) -> String {
    let trimmed = raw.trim();

    // Case 1: ShaderLab Material property (plaintext from ownself)
    if let Some(first_rest) = trimmed.strip_prefix("Material property ") {
        let mut lines = first_rest.lines();
        let head = lines.next().unwrap_or("").trim();
        let mut prop_type = "";
        let mut prop_default = "";
        for l in lines {
            if let Some(t) = l.strip_prefix("Type:") {
                prop_type = t.trim();
            } else if let Some(d) = l.strip_prefix("Default:") {
                prop_default = d.trim();
            }
        }
        let (prop_name, display_name) = match head.find('"') {
            Some(i) => (head[..i].trim(), head[i..].trim()),
            None => (head, "\"\""),
        };
        let decl = if !prop_type.is_empty() && !prop_default.is_empty() {
            format!("{prop_name} ({display_name}, {prop_type}) = {prop_default}")
        } else if !prop_type.is_empty() {
            format!("{prop_name} ({display_name}, {prop_type})")
        } else {
            head.to_string()
        };
        // Use built-in `hlsl` fence so Winc's hover renderer applies syntax highlighting
        return build_hover_card("hlsl", "Material Property", &decl, None, &[]);
    }

    // Case 2: One or more fenced code blocks (HLSL symbols, macros, intrinsics)
    if trimmed.contains("```") {
        let (blocks, doc_lines, ref_url, intrinsic_name) = parse_multi_blocks(trimmed);
        if !blocks.is_empty() {
            // Normalize each block and attach Unity-formatted source paths
            let mut normalized: Vec<_> = blocks
                .into_iter()
                .map(|b| {
                    let (hdr, decl) = normalize_hlsl_declaration(&b.code, original_text);
                    let src = b
                        .source_uri
                        .as_deref()
                        .map(|u| format_unity_source_path(u, workspace_root));
                    (hdr, decl, src)
                })
                .collect();

            // Prefer D3D11 (active platform) first when multiple API headers declare the same macro
            normalized.sort_by_key(|(_, _, src)| {
                src.as_ref()
                    .map(|(disp, _)| api_backend_rank(disp))
                    .unwrap_or(5)
            });

            let (primary_hdr, primary_decl, primary_src) = normalized.remove(0);

            // Collect other sources sharing the exact same declaration vs distinct declarations
            let mut same_decl_backends: Vec<String> = Vec::new();
            let mut same_decl_other_sources: Vec<(String, String)> = Vec::new();
            let mut extra_distinct_decls: Vec<(String, Option<(String, String)>)> = Vec::new();

            for (_, decl, src) in normalized {
                if decl == primary_decl {
                    if let Some((disp, uri)) = src {
                        if let Some(api) = short_api_label(&disp) {
                            if !same_decl_backends.iter().any(|x| x == api) {
                                same_decl_backends.push(api.to_string());
                            }
                        } else if !same_decl_other_sources.iter().any(|(d, _)| d == &disp) {
                            same_decl_other_sources.push((disp, uri));
                        }
                    }
                } else if !extra_distinct_decls.iter().any(|(d, _)| d == &decl) {
                    extra_distinct_decls.push((decl, src));
                }
            }

            let header = if intrinsic_name.is_some() || ref_url.is_some() {
                "HLSL Intrinsic".to_string()
            } else {
                primary_hdr
            };

            let mut summary_parts = doc_lines;
            for (alt_decl, alt_src) in extra_distinct_decls.into_iter().take(2) {
                let tag = alt_src
                    .as_ref()
                    .and_then(|(d, _)| short_api_label(d))
                    .map(|a| format!(" ({a})"))
                    .unwrap_or_default();
                summary_parts.push(format!("Alternative{tag}: `{alt_decl}`"));
            }
            let summary_joined = summary_parts.join("\n\n");
            let summary_opt = if summary_joined.is_empty() {
                None
            } else {
                Some(summary_joined.as_str())
            };

            let mut footer_lines: Vec<String> = Vec::new();
            if let Some((disp, uri)) = primary_src {
                let mut line = format!("Source: [{disp}]({uri})");
                if !same_decl_backends.is_empty() {
                    line.push_str(&format!(" (+{})", same_decl_backends.join(", ")));
                }
                footer_lines.push(line);
            }
            for (disp, uri) in same_decl_other_sources.into_iter().take(2) {
                footer_lines.push(format!("Source: [{disp}]({uri})"));
            }
            if let Some(url) = ref_url {
                let label = intrinsic_name
                    .map(|n| format!("HLSL Reference: {n}"))
                    .unwrap_or_else(|| "Microsoft HLSL Reference".to_string());
                footer_lines.push(format!("[{label}]({url})"));
            }

            return build_hover_card("hlsl", &header, &primary_decl, summary_opt, &footer_lines);
        }
    }

    // Case 3: Plaintext ShaderLab keyword / directive documentation
    let lines: Vec<&str> = original_text.split('\n').collect();
    let hlsl_mask = compute_hlsl_block_mask(&lines, is_shaderlab);
    let in_hlsl = hlsl_mask
        .get(pos.line as usize)
        .copied()
        .unwrap_or(!is_shaderlab);
    let header = if in_hlsl { "HLSL" } else { "ShaderLab Keyword" };
    let decl = cursor_word.unwrap_or("").trim();

    if !decl.is_empty() {
        build_hover_card("hlsl", header, decl, Some(trimmed), &[])
    } else {
        trimmed.to_string()
    }
}

fn normalize_hlsl_declaration(code: &str, original_text: &str) -> (String, String) {
    let single = code.lines().map(str::trim).collect::<Vec<_>>().join(" ");
    let clean_sig = clean_signature_spacing(&single);

    if clean_sig.starts_with("#define ") {
        return ("Macro".to_string(), clean_sig);
    }
    if let Some(rest) = clean_sig.strip_prefix("Structure ") {
        let parts: Vec<&str> = rest.split_whitespace().collect();
        let name = parts.first().copied().unwrap_or(rest);
        return ("Struct".to_string(), format!("struct {name}"));
    }
    if let Some(rest) = clean_sig.strip_prefix("Field ") {
        let enriched =
            enrich_field_semantic(rest, original_text).unwrap_or_else(|| rest.to_string());
        return ("Field".to_string(), enriched);
    }
    if let Some(rest) = clean_sig.strip_prefix("Parameter ") {
        return ("Parameter".to_string(), rest.to_string());
    }
    if let Some(rest) = clean_sig
        .strip_prefix("Variable ")
        .or_else(|| clean_sig.strip_prefix("Local variable "))
    {
        return ("Local Variable".to_string(), rest.to_string());
    }
    if let Some(rest) = clean_sig.strip_prefix("Constant ") {
        return ("Constant".to_string(), rest.to_string());
    }
    if let Some(rest) = clean_sig.strip_prefix("Macro ") {
        return ("Macro".to_string(), rest.to_string());
    }
    if clean_sig.contains('(') && clean_sig.ends_with(')') {
        return ("Function".to_string(), clean_sig);
    }

    ("HLSL".to_string(), clean_sig)
}

fn clean_signature_spacing(sig: &str) -> String {
    let mut s = sig.to_string();
    while s.contains("  ") {
        s = s.replace("  ", " ");
    }
    s = s.replace(" (", "(");
    s = s.replace("( ", "(");
    s = s.replace(" )", ")");
    s = s.replace(" ,", ",");
    s = s.replace(" ;", ";");
    s.trim().to_string()
}

fn enrich_field_semantic(decl: &str, original_text: &str) -> Option<String> {
    if decl.contains(':') {
        return None;
    }
    let parts: Vec<&str> = decl.split_whitespace().collect();
    if parts.len() != 2 {
        return None;
    }
    let (ty, name) = (parts[0], parts[1]);
    for line in original_text.lines() {
        let code = line.split("//").next().unwrap_or("").trim();
        if let Some((lhs, rhs)) = code.split_once(':') {
            let lhs_tokens: Vec<&str> = lhs.split_whitespace().collect();
            if lhs_tokens.len() >= 2
                && lhs_tokens[lhs_tokens.len() - 2] == ty
                && lhs_tokens[lhs_tokens.len() - 1] == name
            {
                let sem = rhs.trim().trim_end_matches(';').trim();
                if !sem.is_empty() {
                    return Some(format!("{ty} {name} : {sem}"));
                }
            }
        }
    }
    None
}

fn extract_word_at(text: &str, pos: Position) -> Option<String> {
    let line = text.split('\n').nth(pos.line as usize)?;
    let line = line.strip_suffix('\r').unwrap_or(line);
    let mut byte_idx = line.len();
    let mut utf16 = 0u32;
    for (b, ch) in line.char_indices() {
        if utf16 >= pos.character {
            byte_idx = b;
            break;
        }
        utf16 += ch.len_utf16() as u32;
    }
    let bytes = line.as_bytes();
    let is_word = |b: u8| b.is_ascii_alphanumeric() || b == b'_';
    let mut probe = byte_idx.min(bytes.len());
    if probe == bytes.len() || !is_word(bytes[probe]) {
        if probe > 0 && is_word(bytes[probe - 1]) {
            probe -= 1;
        } else {
            return None;
        }
    }
    let mut start = probe;
    while start > 0 && is_word(bytes[start - 1]) {
        start -= 1;
    }
    let mut end = probe;
    while end < bytes.len() && is_word(bytes[end]) {
        end += 1;
    }
    if start < end {
        Some(line[start..end].to_string())
    } else {
        None
    }
}

pub(crate) fn compute_hlsl_block_mask(lines: &[&str], is_shaderlab: bool) -> Vec<bool> {
    if !is_shaderlab {
        return vec![true; lines.len()];
    }
    let mut mask = vec![false; lines.len()];
    let mut in_hlsl = false;
    for (i, raw) in lines.iter().enumerate() {
        let trimmed = raw
            .strip_suffix('\r')
            .unwrap_or(raw)
            .split("//")
            .next()
            .unwrap_or("")
            .trim();
        if matches!(
            trimmed,
            "HLSLPROGRAM" | "CGPROGRAM" | "HLSLINCLUDE" | "CGINCLUDE"
        ) {
            in_hlsl = true;
            continue;
        }
        if matches!(trimmed, "ENDHLSL" | "ENDCG") {
            in_hlsl = false;
            continue;
        }
        mask[i] = in_hlsl;
    }
    mask
}

fn slice_utf16_with_prev(
    line: &str,
    start_utf16: u32,
    len_utf16: u32,
) -> Option<(&str, Option<char>)> {
    let mut start_byte: Option<usize> = None;
    let mut end_byte: Option<usize> = None;
    let mut cur = 0u32;
    let target_end = start_utf16 + len_utf16;
    for (b, ch) in line.char_indices() {
        if cur == start_utf16 && start_byte.is_none() {
            start_byte = Some(b);
        }
        cur += ch.len_utf16() as u32;
        if cur == target_end && end_byte.is_none() {
            end_byte = Some(b + ch.len_utf8());
            break;
        }
    }
    let sb = start_byte?;
    let eb = end_byte?;
    let prev = line[..sb].chars().rev().find(|c| !c.is_whitespace());
    Some((&line[sb..eb], prev))
}

fn compute_comment_spans(lines: &[&str]) -> Vec<Vec<(u32, u32)>> {
    let mut out = Vec::with_capacity(lines.len());
    let mut in_block = false;
    for raw in lines {
        let line = raw.strip_suffix('\r').unwrap_or(raw);
        let bytes = line.as_bytes();
        let mut spans = Vec::new();
        let mut i = 0usize;
        let mut block_start_col = if in_block { Some(0u32) } else { None };

        while i < bytes.len() {
            if in_block {
                if i + 1 < bytes.len() && bytes[i] == b'*' && bytes[i + 1] == b'/' {
                    let end_col = line[..i + 2].encode_utf16().count() as u32;
                    if let Some(s) = block_start_col.take() {
                        spans.push((s, end_col));
                    }
                    in_block = false;
                    i += 2;
                } else {
                    i += 1;
                }
            } else if i + 1 < bytes.len() && bytes[i] == b'/' && bytes[i + 1] == b'/' {
                let s = line[..i].encode_utf16().count() as u32;
                let e = line.encode_utf16().count() as u32;
                spans.push((s, e));
                break;
            } else if i + 1 < bytes.len() && bytes[i] == b'/' && bytes[i + 1] == b'*' {
                in_block = true;
                block_start_col = Some(line[..i].encode_utf16().count() as u32);
                i += 2;
            } else {
                i += 1;
            }
        }
        if in_block {
            if let Some(s) = block_start_col {
                let e = line.encode_utf16().count() as u32;
                spans.push((s, e));
            }
        }
        out.push(spans);
    }
    out
}

fn looks_like_struct_field_decl(line: &str, start_utf16: u32, len_utf16: u32) -> bool {
    let trimmed = line.trim();
    if trimmed.starts_with('#') || trimmed.starts_with("//") {
        return false;
    }
    if !trimmed.ends_with(';') {
        return false;
    }
    let col = start_utf16 as usize;
    let end = col + len_utf16 as usize;
    let utf16_len = line.encode_utf16().count();
    if end > utf16_len {
        return false;
    }
    let mut start_byte = 0;
    let mut end_byte = line.len();
    let mut seen = 0;
    for (b, ch) in line.char_indices() {
        if seen == col {
            start_byte = b;
        }
        seen += ch.len_utf16();
        if seen == end {
            end_byte = b + ch.len_utf8();
            break;
        }
    }
    let before = line[..start_byte].trim();
    let after = line[end_byte..].trim_start();
    if after.starts_with('(') {
        return false;
    }
    if matches!(
        before,
        "return" | "else" | "case" | "discard" | "break" | "continue"
    ) {
        return false;
    }
    !before.is_empty()
        && before
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || c == '_' || c.is_whitespace())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::preprocessor::{project_source, MacroEnv};
    use std::collections::BTreeMap;

    #[test]
    fn strips_default_library_from_vector_types_and_colors_unity_macros() {
        let src = "\
struct V {
    float4 positionOS : POSITION;
    UNITY_VERTEX_INPUT_INSTANCE_ID
};
TEXTURE2D(_BaseMap);
SAMPLER(sampler_BaseMap);
float foo(V input) {
    return saturate(input.positionOS.x);
}";
        let kw = BTreeMap::new();
        let env = MacroEnv::from_context(&kw, 30, None);
        let proj = project_source(src, &env, false);

        let backend_types: Vec<String> = ["type", "macro", "function"]
            .iter()
            .map(|s| s.to_string())
            .collect();
        let backend_mods: Vec<String> = TOKEN_MODIFIERS.iter().map(|s| s.to_string()).collect();

        // line 1 col 4 len 6: float4 -> type + defaultLibrary (8) => must emit type with mods=0!
        // line 2 col 4 len 30: UNITY_VERTEX_INPUT_INSTANCE_ID -> macro => must emit controlKeyword!
        // line 4 col 0 len 9: TEXTURE2D -> macro => must emit controlKeyword!
        // line 5 col 0 len 7: SAMPLER -> macro => must emit controlKeyword!
        let raw = json!({
            "data": [
                1, 4, 6, 0, 8,
                1, 4, 30, 1, 0,
                2, 0, 9, 1, 0,
                1, 0, 7, 1, 0
            ]
        });

        let fixed =
            postprocess_semantic_tokens(&raw, &backend_types, &backend_mods, src, &proj, false);
        let data: Vec<u64> = fixed["data"]
            .as_array()
            .unwrap()
            .iter()
            .map(|v| v.as_u64().unwrap())
            .collect();
        let mut decoded = Vec::new();
        let mut line = 0u64;
        let mut col = 0u64;
        for chunk in data.chunks(5) {
            line += chunk[0];
            col = if chunk[0] > 0 { chunk[1] } else { col + chunk[1] };
            decoded.push((line, col, chunk[2], chunk[3], chunk[4]));
        }
        assert_eq!(
            decoded,
            vec![(1, 4, 6, TYPE_TYPE as u64, 0)]
        );
    }

    #[test]
    fn deduplicates_multi_api_macro_hover_and_formats_packages_path() {
        let raw = "\
```hlsl
#define TEXTURE2D(textureName)       Texture2D textureName
```
Source:
file:///Users/demo/Unity/MMD4Unity/Library/PackageCache/com.unity.render-pipelines.core@77e675a23c5f/ShaderLibrary/API/Metal.hlsl

```hlsl
#define TEXTURE2D(textureName)       Texture2D textureName
```
Source:
file:///Users/demo/Unity/MMD4Unity/Library/PackageCache/com.unity.render-pipelines.core@77e675a23c5f/ShaderLibrary/API/D3D11.hlsl

```hlsl
#define TEXTURE2D(textureName)       Texture2D textureName
```
Source:
file:///Users/demo/Unity/MMD4Unity/Library/PackageCache/com.unity.render-pipelines.core@77e675a23c5f/ShaderLibrary/API/Vulkan.hlsl

Potential physical written declarations; alternatives not selected.";

        let out = normalize_hover_markdown(
            raw,
            Some("TEXTURE2D"),
            "TEXTURE2D(_BaseMap);",
            Position { line: 0, character: 2 },
            false,
            Some(Path::new("/Users/demo/Unity/MMD4Unity")),
        );
        assert!(out.starts_with("```hlsl\n// Macro\n#define TEXTURE2D(textureName) Texture2D textureName\n```"));
        assert!(out.contains("[Packages/com.unity.render-pipelines.core/ShaderLibrary/API/D3D11.hlsl](file:///Users/demo/Unity/MMD4Unity/Library/PackageCache/com.unity.render-pipelines.core@77e675a23c5f/ShaderLibrary/API/D3D11.hlsl) (+Metal, Vulkan)"));
        assert!(!out.contains("Potential physical written declarations"));
        assert_eq!(out.matches("#define TEXTURE2D").count(), 1);
    }

    #[test]
    fn hlsl_intrinsics_is_strictly_sorted_for_binary_search() {
        for pair in HLSL_INTRINSICS.windows(2) {
            assert!(
                pair[0] < pair[1],
                "HLSL_INTRINSICS out of ASCII order: {:?} >= {:?}",
                pair[0],
                pair[1]
            );
        }
        assert!(is_hlsl_intrinsic("saturate"));
        assert!(is_hlsl_intrinsic("AllMemoryBarrier"));
        assert!(!is_hlsl_intrinsic("NotAnIntrinsic"));
    }

    #[test]
    fn detects_pure_shell_shaderlab_files() {
        let shell = r#"
Shader "Custom/Lit" {
    SubShader {
        Pass {
            HLSLPROGRAM
            #pragma target 4.5
            #pragma vertex DepthOnlyVertex
            #include "DepthOnlyPass.hlsl"
            // just a comment
            ENDHLSL
        }
    }
}
"#;
        assert!(!has_inline_hlsl_code(shell, true));

        let inline = r#"
Shader "Custom/Inline" {
    SubShader {
        Pass {
            HLSLPROGRAM
            float4 vert(float4 p : POSITION) : SV_POSITION { return p; }
            ENDHLSL
        }
    }
}
"#;
        assert!(has_inline_hlsl_code(inline, true));
        assert!(has_inline_hlsl_code("#pragma vertex foo\n", false));
    }
}

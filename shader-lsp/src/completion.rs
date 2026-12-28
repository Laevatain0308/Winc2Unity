use crate::protocol::Position;
use crate::semantic::{compute_hlsl_block_mask, is_hlsl_intrinsic, HLSL_INTRINSICS};
use crate::shaderlab::{ShaderContext, ShaderIndex};
use serde_json::{json, Map, Value};
use std::collections::{HashMap, HashSet};
use std::path::Path;

// LSP CompletionItemKind constants
const KIND_METHOD: u64 = 2;
const KIND_FUNCTION: u64 = 3;
const KIND_FIELD: u64 = 5;
const KIND_VARIABLE: u64 = 6;
const KIND_CLASS: u64 = 7;
const KIND_PROPERTY: u64 = 10;
const KIND_VALUE: u64 = 12;
const KIND_ENUM_MEMBER: u64 = 20;
const KIND_KEYWORD: u64 = 14;
const KIND_SNIPPET: u64 = 15;
const KIND_CONSTANT: u64 = 21;
const KIND_STRUCT: u64 = 22;

const HLSL_KEYWORDS: &[&str] = &[
    "bool",
    "bool2",
    "bool3",
    "bool4",
    "break",
    "case",
    "cbuffer",
    "centroid",
    "const",
    "continue",
    "default",
    "discard",
    "do",
    "double",
    "dword",
    "else",
    "false",
    "float",
    "float2",
    "float2x2",
    "float3",
    "float3x3",
    "float3x4",
    "float4",
    "float4x4",
    "for",
    "half",
    "half2",
    "half2x2",
    "half3",
    "half3x3",
    "half4",
    "half4x4",
    "if",
    "in",
    "inline",
    "inout",
    "int",
    "int2",
    "int3",
    "int4",
    "linear",
    "matrix",
    "nointerpolation",
    "noperspective",
    "out",
    "real",
    "real2",
    "real3",
    "real4",
    "real3x3",
    "real4x4",
    "return",
    "SamplerState",
    "SamplerComparisonState",
    "static",
    "struct",
    "switch",
    "Texture2D",
    "Texture2DArray",
    "Texture3D",
    "TextureCube",
    "true",
    "uint",
    "uint2",
    "uint3",
    "uint4",
    "uniform",
    "vector",
    "void",
    "while",
];

const UNITY_BUILTIN_GLOBALS: &[&str] = &[
    "_Time",
    "_SinTime",
    "_CosTime",
    "_DeltaTime",
    "_WorldSpaceCameraPos",
    "_ProjectionParams",
    "_ScreenParams",
    "_ZBufferParams",
    "unity_OrthoParams",
    "unity_ObjectToWorld",
    "unity_WorldToObject",
    "unity_MatrixV",
    "unity_MatrixInvV",
    "unity_MatrixP",
    "unity_MatrixVP",
    "unity_LODFade",
    "unity_WorldTransformParams",
    "unity_LightData",
    "unity_SpecCube0",
    "unity_SpecCube0_HDR",
    "unity_SHAr",
    "unity_SHAg",
    "unity_SHAb",
    "unity_SHBr",
    "unity_SHBg",
    "unity_SHBb",
    "unity_SHC",
    "unity_Lightmap",
    "unity_LightmapST",
    "unity_DynamicLightmapST",
    "unity_FogColor",
    "unity_FogParams",
];

const UNITY_CORE_MACROS: &[&str] = &[
    "CBUFFER_START",
    "CBUFFER_END",
    "TEXTURE2D",
    "TEXTURE2D_X",
    "TEXTURE2D_ARRAY",
    "TEXTURE3D",
    "TEXTURECUBE",
    "SAMPLER",
    "SAMPLER_CMP",
    "SAMPLE_TEXTURE2D",
    "SAMPLE_TEXTURE2D_LOD",
    "SAMPLE_TEXTURE2D_BIAS",
    "SAMPLE_TEXTURE2D_GRAD",
    "SAMPLE_TEXTURE2D_X",
    "SAMPLE_TEXTURECUBE",
    "LOAD_TEXTURE2D",
    "TRANSFORM_TEX",
    "ZERO_INITIALIZE",
    "UNITY_SETUP_INSTANCE_ID",
    "UNITY_TRANSFER_INSTANCE_ID",
    "UNITY_INITIALIZE_VERTEX_OUTPUT_STEREO",
    "UNITY_SETUP_STEREO_EYE_INDEX_POST_VERTEX",
    "UNITY_VERTEX_INPUT_INSTANCE_ID",
    "UNITY_VERTEX_OUTPUT_STEREO",
    "OUTPUT_LIGHTMAP_UV",
    "OUTPUT_SH",
    "SAMPLE_GI",
];

const PRAGMA_DIRECTIVES: &[(&str, &str, &str)] = &[
    ("vertex", "0", "Vertex shader entry point"),
    ("fragment", "0", "Fragment shader entry point"),
    ("shader_feature_local", "0", "Local keyword variant (stripped if unused)"),
    ("shader_feature", "0", "Global keyword variant (stripped if unused)"),
    ("multi_compile_local", "0", "Local multi-compile variant"),
    ("multi_compile", "0", "Global multi-compile variant"),
    ("target", "0", "Shader compilation target level (e.g. 2.0, 3.5, 4.5)"),
    ("kernel", "0", "Compute shader kernel entry point"),
    ("shader_feature_local_fragment", "1", "Fragment-only local shader_feature"),
    ("shader_feature_fragment", "1", "Fragment-only global shader_feature"),
    ("shader_feature_local_vertex", "1", "Vertex-only local shader_feature"),
    ("multi_compile_local_fragment", "1", "Fragment-only local multi_compile"),
    ("multi_compile_fragment", "1", "Fragment-only global multi_compile"),
    ("multi_compile_vertex", "1", "Vertex-only multi_compile"),
    ("multi_compile_fog", "1", "Built-in fog variants"),
    ("multi_compile_instancing", "1", "GPU Instancing variants"),
    ("multi_compile_fwdbase", "1", "Built-in ForwardBase variants"),
    ("multi_compile_shadowcaster", "1", "Shadow caster variants"),
    ("instancing_options", "1", "GPU Instancing compiler options"),
    ("require", "1", "Required GPU shader features"),
    ("exclude_renderers", "1", "Exclude graphics APIs"),
    ("only_renderers", "1", "Compile only for listed graphics APIs"),
    ("geometry", "1", "Geometry shader entry point"),
    ("hull", "1", "Hull (tessellation control) entry point"),
    ("domain", "1", "Domain (tessellation eval) entry point"),
    ("enable_d3d11_debug_symbols", "1", "Keep D3D11 debug symbols"),
    ("prefer_hlslcc", "1", "Prefer HLSLcc cross-compiler"),
];

const UNITY_PLATFORM_MACROS: &[(&str, &str)] = &[
    ("SHADER_API_D3D11", "Direct3D 11 target"),
    ("SHADER_API_METAL", "Apple Metal target"),
    ("SHADER_API_VULKAN", "Vulkan target"),
    ("SHADER_API_GLES3", "OpenGL ES 3.0 target"),
    ("SHADER_API_GLCORE", "Desktop OpenGL Core target"),
    ("SHADER_API_DESKTOP", "Desktop graphics API"),
    ("SHADER_API_MOBILE", "Mobile graphics API"),
    ("UNITY_REVERSED_Z", "Reversed depth buffer (1 near, 0 far)"),
    ("UNITY_UV_STARTS_AT_TOP", "Texture V=0 at top"),
    ("UNITY_COLORSPACE_GAMMA", "Gamma color space active"),
    ("UNITY_SINGLE_PASS_STEREO", "Single-pass stereo XR"),
    ("INSTANCING_ON", "GPU Instancing enabled"),
    ("DOTS_INSTANCING_ON", "DOTS / Hybrid Renderer instancing"),
    ("SHADER_STAGE_VERTEX", "Vertex shader stage"),
    ("SHADER_STAGE_FRAGMENT", "Fragment shader stage"),
    ("SHADER_STAGE_COMPUTE", "Compute shader stage"),
    ("LIGHTMAP_ON", "Baked lightmap enabled"),
    ("FOG_LINEAR", "Linear fog enabled"),
    ("FOG_EXP", "Exponential fog enabled"),
    ("FOG_EXP2", "Exponential-squared fog enabled"),
    ("LOD_FADE_CROSSFADE", "LOD crossfade enabled"),
];

const PREPROCESSOR_DIRECTIVES: &[(&str, &str, &str, &str, &str)] = &[
    (
        "if defined",
        "00",
        "if defined(${1:KEYWORD})$0",
        "#if defined(KEYWORD)",
        "Conditional compilation when macro is defined",
    ),
    (
        "ifdef",
        "01",
        "ifdef ${1:KEYWORD}$0",
        "#ifdef KEYWORD",
        "Conditional compilation when macro is defined",
    ),
    (
        "ifndef",
        "02",
        "ifndef ${1:KEYWORD}$0",
        "#ifndef KEYWORD",
        "Conditional compilation when macro is NOT defined",
    ),
    (
        "if",
        "03",
        "if ${1:condition}$0",
        "#if condition",
        "Preprocessor conditional expression",
    ),
    (
        "elif defined",
        "04",
        "elif defined(${1:KEYWORD})$0",
        "#elif defined(KEYWORD)",
        "Else-if branch when macro is defined",
    ),
    (
        "elif",
        "05",
        "elif ${1:condition}$0",
        "#elif condition",
        "Else-if preprocessor branch",
    ),
    ("else", "06", "else", "#else", "Fallback preprocessor branch"),
    (
        "endif",
        "07",
        "endif",
        "#endif",
        "End conditional compilation block",
    ),
    (
        "include",
        "08",
        "include \"${1:path}\"$0",
        "#include \"path\"",
        "Include HLSL header file",
    ),
    (
        "include_with_pragmas",
        "09",
        "include_with_pragmas \"${1:path}\"$0",
        "#include_with_pragmas \"path\"",
        "Include HLSL header and import its #pragma directives",
    ),
    (
        "pragma",
        "10",
        "pragma $0",
        "#pragma directive",
        "Unity shader compiler directive",
    ),
    (
        "define",
        "11",
        "define ${1:NAME} ${2:1}$0",
        "#define NAME value",
        "Define a preprocessor macro",
    ),
    (
        "undef",
        "12",
        "undef ${1:NAME}$0",
        "#undef NAME",
        "Undefine a preprocessor macro",
    ),
];

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum SemanticKind {
    Return,
    VaryingStruct,
    InputOrParam,
}

#[derive(Debug, Clone, PartialEq, Eq)]
enum LocalContext {
    PreprocessorDirective,
    Semantic(SemanticKind),
    PragmaDirective,
    PragmaEntryPoint(String),
    PragmaTarget,
    PragmaKeywords,
    MacroCondition { allow_defined: bool },
    ShaderLabRenderState(String),
}

fn make_sort_text(tier: &str, label: &str) -> String {
    format!("{tier}\t{}\t{label}", label.to_ascii_lowercase())
}

fn format_hlsl_doc(code: &str, summary: Option<&str>) -> Value {
    let mut md = format!("```hlsl\n{}\n```", code.trim());
    if let Some(s) = summary {
        let s = s.trim();
        if !s.is_empty() && s != code.trim() {
            md.push_str("\n\n---\n\n");
            md.push_str(s);
        }
    }
    json!({
        "kind": "markdown",
        "value": md,
    })
}

fn make_item(
    label: &str,
    kind: u64,
    tier: &str,
    code_doc: Option<&str>,
    summary: Option<&str>,
    desc: Option<&str>,
) -> Value {
    let mut obj = Map::new();
    obj.insert("label".into(), Value::String(label.to_string()));
    obj.insert("kind".into(), Value::from(kind));
    obj.insert("sortText".into(), Value::String(make_sort_text(tier, label)));
    if let Some(code) = code_doc.filter(|s| !s.trim().is_empty()) {
        obj.insert("documentation".into(), format_hlsl_doc(code, summary));
    } else if let Some(s) = summary.filter(|s| !s.trim().is_empty()) {
        obj.insert(
            "documentation".into(),
            json!({ "kind": "markdown", "value": s }),
        );
    }
    if let Some(desc_str) = desc {
        if !desc_str.is_empty() {
            obj.insert(
                "labelDetails".into(),
                json!({ "description": desc_str }),
            );
        }
    }
    Value::Object(obj)
}

fn slice_before_cursor(line: &str, utf16_col: u32) -> (&str, &str) {
    let mut byte_idx = line.len();
    let mut cur = 0u32;
    for (b, ch) in line.char_indices() {
        if cur >= utf16_col {
            byte_idx = b;
            break;
        }
        cur += ch.len_utf16() as u32;
    }
    (&line[..byte_idx], &line[byte_idx..])
}

fn trailing_ident(s: &str) -> (&str, &str) {
    let bytes = s.as_bytes();
    let mut i = bytes.len();
    while i > 0 && (bytes[i - 1].is_ascii_alphanumeric() || bytes[i - 1] == b'_') {
        i -= 1;
    }
    (&s[..i], &s[i..])
}

fn is_subsequence(needle_low: &str, haystack: &str) -> bool {
    let mut needle = needle_low.bytes();
    let Some(mut target) = needle.next() else {
        return true;
    };
    for b in haystack.bytes() {
        if b.to_ascii_lowercase() == target {
            match needle.next() {
                Some(next) => target = next,
                None => return true,
            }
        }
    }
    false
}

fn in_comment(before: &str) -> bool {
    before.contains("//")
}

/// Detect whether the cursor sits in a specialized completion context we can answer
/// immediately in Rust (<0.1ms) with Rider-grade precision.
fn detect_local_context(
    lines: &[&str],
    pos: Position,
    in_hlsl: bool,
    is_shaderlab: bool,
) -> Option<(LocalContext, String)> {
    let line_idx = pos.line as usize;
    let raw_line = lines.get(line_idx).copied().unwrap_or("");
    let line = raw_line.strip_suffix('\r').unwrap_or(raw_line);
    let (before, _after) = slice_before_cursor(line, pos.character);
    if in_comment(before) {
        return None;
    }

    let trimmed = before.trim_start();

    // 1. Preprocessor directives (valid inside HLSL blocks and .hlsl files)
    if in_hlsl && trimmed.starts_with('#') {
        let after_hash = trimmed[1..].trim_start();
        // `#|`, `#i|`, `#ifd|`, `#inc|`, `#pr|` -> directive keyword completion
        if !after_hash
            .chars()
            .any(|c| c.is_whitespace() || c == '(' || c == '"')
        {
            return Some((LocalContext::PreprocessorDirective, after_hash.to_string()));
        }

        if let Some(rest) = after_hash.strip_prefix("pragma") {
            if rest.starts_with(|c: char| c.is_whitespace()) {
                let body = rest.trim_start();
                let ends_ws = body.is_empty()
                    || body
                        .chars()
                        .last()
                        .map(|c| c.is_whitespace())
                        .unwrap_or(false);
                let parts: Vec<&str> = body.split_whitespace().collect();
                if parts.is_empty() || (parts.len() == 1 && !ends_ws) {
                    let prefix = parts.first().copied().unwrap_or("").to_string();
                    return Some((LocalContext::PragmaDirective, prefix));
                }
                let directive = parts[0];
                let prefix = if ends_ws {
                    String::new()
                } else {
                    parts.last().copied().unwrap_or("").to_string()
                };
                match directive {
                    "vertex" | "fragment" | "kernel" | "geometry" | "hull" | "domain" => {
                        if parts.len() == 1 || (parts.len() == 2 && !ends_ws) {
                            return Some((
                                LocalContext::PragmaEntryPoint(directive.to_string()),
                                prefix,
                            ));
                        }
                    }
                    "target" => {
                        if parts.len() == 1 || (parts.len() == 2 && !ends_ws) {
                            return Some((LocalContext::PragmaTarget, prefix));
                        }
                    }
                    d if d.starts_with("shader_feature") || d.starts_with("multi_compile") => {
                        return Some((LocalContext::PragmaKeywords, prefix));
                    }
                    _ => {}
                }
            }
        }

        // `#if defined(|`, `#if d|`, `#elif d|`, `#ifdef |`, `#ifndef |`
        if after_hash.starts_with("ifdef ")
            || after_hash.starts_with("ifndef ")
            || after_hash.starts_with("if ")
            || after_hash.starts_with("elif ")
        {
            let (before_ident, prefix) = trailing_ident(after_hash);
            let bi_trim = before_ident.trim_end();
            let is_ifdef = bi_trim == "ifdef" || bi_trim == "ifndef";
            let is_inside_defined = bi_trim.ends_with("defined(")
                || bi_trim.ends_with("defined (")
                || bi_trim.ends_with("defined");
            let is_if_expr_slot = (after_hash.starts_with("if ") || after_hash.starts_with("elif "))
                && (bi_trim.ends_with("if")
                    || bi_trim.ends_with("elif")
                    || bi_trim.ends_with("&&")
                    || bi_trim.ends_with("||")
                    || bi_trim.ends_with('!')
                    || bi_trim.ends_with('('));
            if is_ifdef || is_inside_defined {
                return Some((
                    LocalContext::MacroCondition {
                        allow_defined: false,
                    },
                    prefix.to_string(),
                ));
            }
            if is_if_expr_slot {
                return Some((
                    LocalContext::MacroCondition {
                        allow_defined: true,
                    },
                    prefix.to_string(),
                ));
            }
        }
        return None;
    }

    // 2. HLSL semantic position (`float4 pos : |` or `half4 frag(...) : |`)
    if in_hlsl {
        let (before_ident, prefix) = trailing_ident(before);
        let bi_trim = before_ident.trim_end();
        if bi_trim.ends_with(':') && !bi_trim.ends_with("::") {
            let before_colon = bi_trim[..bi_trim.len() - 1].trim_end();
            // Reject ternary `cond ? a : b` and `case X:` / `default:`
            if !before_colon.contains('?')
                && !before_colon.starts_with("case ")
                && before_colon != "default"
                && !before_colon.is_empty()
            {
                if before_colon.ends_with(')') {
                    return Some((
                        LocalContext::Semantic(SemanticKind::Return),
                        prefix.to_string(),
                    ));
                }
                // Check `<type> <ident>` before `:`
                let toks: Vec<&str> = before_colon
                    .split(|c: char| c.is_whitespace() || c == '(' || c == ',')
                    .filter(|t| !t.is_empty())
                    .collect();
                if toks.len() >= 2 {
                    let kind = if enclosing_struct_looks_like_varying(lines, line_idx) {
                        SemanticKind::VaryingStruct
                    } else {
                        SemanticKind::InputOrParam
                    };
                    return Some((LocalContext::Semantic(kind), prefix.to_string()));
                }
            }
        }
    }

    // 3. ShaderLab render-state values (outside HLSL blocks)
    if is_shaderlab && !in_hlsl {
        let parts: Vec<&str> = trimmed.split_whitespace().collect();
        let ends_ws = trimmed
            .chars()
            .last()
            .map(|c| c.is_whitespace())
            .unwrap_or(false);
        if !parts.is_empty() && (parts.len() >= 2 || (parts.len() == 1 && ends_ws)) {
            let cmd = parts[0];
            if matches!(
                cmd,
                "Cull"
                    | "ZWrite"
                    | "ZTest"
                    | "Blend"
                    | "BlendOp"
                    | "ColorMask"
                    | "AlphaToMask"
                    | "Conservative"
            ) {
                let prefix = if ends_ws {
                    String::new()
                } else {
                    parts.last().copied().unwrap_or("").to_string()
                };
                return Some((
                    LocalContext::ShaderLabRenderState(cmd.to_string()),
                    prefix,
                ));
            }
        }
    }

    None
}

fn enclosing_struct_looks_like_varying(lines: &[&str], line_idx: usize) -> bool {
    let start = line_idx.saturating_sub(40);
    for i in (start..=line_idx).rev() {
        let t = lines[i].trim();
        if let Some(rest) = t.strip_prefix("struct ") {
            let name = rest
                .split(|c: char| c.is_whitespace() || c == '{')
                .next()
                .unwrap_or("")
                .to_ascii_lowercase();
            return name.contains("varying")
                || name.contains("v2f")
                || name.contains("out")
                || name.contains("interpolator")
                || name.contains("frag");
        }
        if t == "};" {
            break;
        }
    }
    false
}

/// Try answering completion locally in Rust for specialized Rider contexts
/// (HLSL semantics, `#pragma`, `#if defined(...)`, ShaderLab render-state values).
/// Returns `Some(CompletionList JSON)` if handled, `None` to fall through to `ownself`.
pub fn try_local_completion(
    original_text: &str,
    pos: Position,
    is_shaderlab: bool,
    doc_path: &Path,
    index: &ShaderIndex,
    active_context: Option<&ShaderContext>,
    enabled_keywords: &HashSet<String>,
) -> Option<Value> {
    let lines: Vec<&str> = original_text.split('\n').collect();
    let hlsl_mask = compute_hlsl_block_mask(&lines, is_shaderlab);
    let in_hlsl = hlsl_mask
        .get(pos.line as usize)
        .copied()
        .unwrap_or(!is_shaderlab);

    let (ctx, prefix) = detect_local_context(&lines, pos, in_hlsl, is_shaderlab)?;
    let p_low = prefix.to_ascii_lowercase();

    let mut items: Vec<Value> = match ctx {
        LocalContext::PreprocessorDirective => PREPROCESSOR_DIRECTIVES
            .iter()
            .map(|&(label, tier, snippet, sig, doc)| {
                let mut item = make_item(
                    label,
                    KIND_KEYWORD,
                    tier,
                    Some(sig),
                    Some(doc),
                    Some("directive"),
                );
                if let Value::Object(ref mut obj) = item {
                    obj.insert("insertText".into(), Value::String(snippet.to_string()));
                    if snippet.contains('$') {
                        obj.insert("insertTextFormat".into(), Value::from(2));
                    }
                }
                item
            })
            .collect(),
        LocalContext::Semantic(sem_kind) => build_semantic_items(sem_kind),
        LocalContext::PragmaDirective => PRAGMA_DIRECTIVES
            .iter()
            .map(|(name, tier, desc)| {
                let sig = format!("#pragma {name}");
                make_item(name, KIND_KEYWORD, tier, Some(&sig), Some(desc), Some("pragma"))
            })
            .collect(),
        LocalContext::PragmaEntryPoint(stage) => {
            build_pragma_entry_items(original_text, doc_path, index, &stage)
        }
        LocalContext::PragmaTarget => {
            let targets = [
                ("2.0", "0", "DirectX 9 / OpenGL ES 2.0"),
                ("2.5", "0", "DX9 SM2.0 + derivatives"),
                ("3.0", "0", "DirectX 9 SM3.0 / OpenGL ES 3.0"),
                ("3.5", "0", "OpenGL ES 3.0 / Metal / Vulkan (URP default)"),
                ("4.0", "1", "DX10 SM4.0 + geometry shaders"),
                ("4.5", "0", "DX11 SM5.0 / Metal / Vulkan (URP Lit)"),
                ("4.6", "1", "Tessellation + compute"),
                ("5.0", "1", "Full SM5.0"),
            ];
            targets
                .iter()
                .map(|(v, t, d)| {
                    let sig = format!("#pragma target {v}");
                    make_item(v, KIND_VALUE, t, Some(&sig), Some(d), Some("target"))
                })
                .collect()
        }
        LocalContext::PragmaKeywords => {
            let mut list = vec![make_item(
                "_",
                KIND_KEYWORD,
                "0",
                Some("#pragma shader_feature_local _ KEYWORD"),
                Some("Implicit disabled variant"),
                Some("default off"),
            )];
            if let Some(sc) = active_context {
                for kw in sc.all_keywords() {
                    list.push(make_item(
                        &kw,
                        KIND_CONSTANT,
                        "1",
                        Some(&kw),
                        Some("Declared keyword"),
                        Some("keyword"),
                    ));
                }
            }
            list
        }
        LocalContext::MacroCondition { allow_defined } => {
            let mut list = Vec::new();
            let mut seen = HashSet::new();
            if allow_defined {
                let mut def_item = make_item(
                    "defined",
                    KIND_KEYWORD,
                    "00",
                    Some("defined(KEYWORD)"),
                    Some("Checks whether a preprocessor macro or shader keyword is defined."),
                    Some("operator"),
                );
                if let Value::Object(ref mut obj) = def_item {
                    obj.insert(
                        "labelDetails".into(),
                        json!({ "detail": "(KEYWORD)", "description": "operator" }),
                    );
                    obj.insert(
                        "insertText".into(),
                        Value::String("defined(${1:KEYWORD})$0".to_string()),
                    );
                    obj.insert("insertTextFormat".into(), Value::from(2));
                }
                list.push(def_item);
                seen.insert("defined".to_string());
            }
            if let Some(sc) = active_context {
                let resolved = sc.resolve_keyword_states(enabled_keywords);
                for (kw, on) in resolved {
                    seen.insert(kw.clone());
                    let state = if on { "Keyword (ON)" } else { "Keyword (OFF)" };
                    let code = format!("#define {kw} // {state}");
                    list.push(make_item(
                        &kw,
                        KIND_CONSTANT,
                        "0",
                        Some(&code),
                        Some(state),
                        Some(state),
                    ));
                }
            }
            for def_name in extract_file_defines(original_text) {
                if !is_include_guard_macro(&def_name) && seen.insert(def_name.clone()) {
                    let code = format!("#define {def_name}");
                    list.push(make_item(
                        &def_name,
                        KIND_CONSTANT,
                        "1",
                        Some(&code),
                        Some("Defined in current file"),
                        Some("macro"),
                    ));
                }
            }
            for (name, desc) in UNITY_PLATFORM_MACROS {
                if seen.insert((*name).to_string()) {
                    list.push(make_item(
                        name,
                        KIND_CONSTANT,
                        "2",
                        Some(name),
                        Some(desc),
                        Some("Unity macro"),
                    ));
                }
            }
            list
        }
        LocalContext::ShaderLabRenderState(cmd) => build_render_state_items(&cmd),
    };

    if !p_low.is_empty() {
        items.retain(|it| {
            it.get("label")
                .and_then(Value::as_str)
                .map(|l| is_subsequence(&p_low, l))
                .unwrap_or(false)
        });
    }

    items.sort_by(|a, b| {
        let sa = a.get("sortText").and_then(Value::as_str).unwrap_or("");
        let sb = b.get("sortText").and_then(Value::as_str).unwrap_or("");
        sa.cmp(sb)
    });

    Some(json!({
        "isIncomplete": false,
        "items": items,
    }))
}

fn build_semantic_items(kind: SemanticKind) -> Vec<Value> {
    let entries: &[(&str, &str, &str, &str, &str)] = &[
        // (name, doc, tier_return, tier_varying, tier_input)
        ("SV_Target", "Fragment render target 0 color output", "00", "10", "20"),
        ("SV_POSITION", "Clip-space position (VS out / PS in)", "01", "00", "06"),
        ("SV_Depth", "Fragment depth output", "02", "20", "30"),
        ("SV_Target0", "MRT render target 0", "03", "21", "31"),
        ("SV_Target1", "MRT render target 1", "04", "22", "32"),
        ("SV_Target2", "MRT render target 2", "05", "23", "33"),
        ("SV_Target3", "MRT render target 3", "06", "24", "34"),
        ("POSITION", "Object-space vertex position", "30", "15", "00"),
        ("NORMAL", "Vertex normal vector", "31", "16", "01"),
        ("TANGENT", "Vertex tangent vector (xyz + handedness w)", "32", "17", "02"),
        ("TEXCOORD0", "UV / interpolator channel 0", "20", "01", "03"),
        ("TEXCOORD1", "UV / interpolator channel 1", "21", "02", "04"),
        ("TEXCOORD2", "UV / interpolator channel 2", "22", "03", "10"),
        ("TEXCOORD3", "UV / interpolator channel 3", "23", "04", "11"),
        ("TEXCOORD4", "UV / interpolator channel 4", "24", "05", "12"),
        ("TEXCOORD5", "UV / interpolator channel 5", "25", "06", "13"),
        ("TEXCOORD6", "UV / interpolator channel 6", "26", "07", "14"),
        ("TEXCOORD7", "UV / interpolator channel 7", "27", "08", "15"),
        ("COLOR", "Vertex / interpolator color", "15", "09", "05"),
        ("COLOR0", "Vertex color channel 0", "16", "11", "16"),
        ("COLOR1", "Vertex color channel 1", "17", "12", "17"),
        ("SV_IsFrontFace", "Front-facing triangle flag (PS input)", "33", "18", "07"),
        ("SV_VertexID", "Vertex index (VS input)", "34", "30", "08"),
        ("SV_InstanceID", "Instance index (VS/PS)", "35", "19", "09"),
        ("SV_PrimitiveID", "Primitive index", "36", "31", "21"),
        ("BLENDWEIGHT", "Skinned mesh bone weights", "37", "32", "22"),
        ("BLENDINDICES", "Skinned mesh bone indices", "38", "33", "23"),
        ("VFACE", "Legacy front-face semantic (SM3)", "39", "34", "24"),
        ("VPOS", "Legacy screen-space position (SM3)", "40", "35", "25"),
        ("SV_DispatchThreadID", "Compute global thread ID", "41", "36", "26"),
        ("SV_GroupThreadID", "Compute thread ID within group", "42", "37", "27"),
        ("SV_GroupID", "Compute thread group ID", "43", "38", "28"),
        ("SV_GroupIndex", "Compute flattened group index", "44", "39", "29"),
    ];

    entries
        .iter()
        .map(|&(name, doc, t_ret, t_var, t_in)| {
            let tier = match kind {
                SemanticKind::Return => t_ret,
                SemanticKind::VaryingStruct => t_var,
                SemanticKind::InputOrParam => t_in,
            };
            make_item(
                name,
                KIND_ENUM_MEMBER,
                tier,
                Some(&format!(": {name}")),
                Some(doc),
                Some("Semantic"),
            )
        })
        .collect()
}

fn build_pragma_entry_items(
    original_text: &str,
    doc_path: &Path,
    index: &ShaderIndex,
    stage: &str,
) -> Vec<Value> {
    let funcs = index.collect_candidate_functions(doc_path, original_text);
    let mut items = Vec::with_capacity(funcs.len());
    for (fn_name, source_label) in funcs {
        let low = fn_name.to_ascii_lowercase();
        let stage_match = match stage {
            "vertex" => low.contains("vert") || low.starts_with("vs"),
            "fragment" => low.contains("frag") || low.starts_with("ps") || low.contains("pixel"),
            "kernel" => low.contains("cs") || low.contains("kernel") || low.contains("compute"),
            "geometry" => low.contains("geom") || low.starts_with("gs"),
            "hull" => low.contains("hull") || low.starts_with("hs"),
            "domain" => low.contains("domain") || low.starts_with("ds"),
            _ => false,
        };
        let tier = if stage_match { "0" } else { "1" };
        items.push(make_item(
            &fn_name,
            KIND_FUNCTION,
            tier,
            Some(&format!("#pragma {stage} {fn_name}")),
            Some(&format!("Defined in `{source_label}`")),
            Some(&source_label),
        ));
    }
    items
}

fn build_render_state_items(cmd: &str) -> Vec<Value> {
    let list: &[(&str, &str, &str)] = match cmd {
        "Cull" => &[
            ("Back", "0", "Cull back-facing polygons (default)"),
            ("Front", "0", "Cull front-facing polygons"),
            ("Off", "0", "Disable backface culling (double-sided)"),
        ],
        "ZWrite" => &[
            ("On", "0", "Write depth to depth buffer"),
            ("Off", "0", "Do not write to depth buffer"),
        ],
        "ZTest" => &[
            ("LEqual", "0", "Pass if depth <= buffer (default)"),
            ("Less", "0", "Pass if depth < buffer"),
            ("Equal", "1", "Pass if depth == buffer"),
            ("GEqual", "1", "Pass if depth >= buffer"),
            ("Greater", "1", "Pass if depth > buffer"),
            ("NotEqual", "1", "Pass if depth != buffer"),
            ("Always", "0", "Always pass depth test"),
        ],
        "Blend" => &[
            ("SrcAlpha OneMinusSrcAlpha", "0", "Traditional alpha blending"),
            ("One OneMinusSrcAlpha", "0", "Premultiplied alpha blending"),
            ("One One", "0", "Additive blending"),
            ("SrcAlpha One", "0", "Soft additive blending"),
            ("DstColor Zero", "1", "Multiplicative blending"),
            ("Off", "0", "Disable blending"),
            ("One", "1", "Blend factor 1"),
            ("Zero", "1", "Blend factor 0"),
            ("SrcAlpha", "1", "Source alpha factor"),
            ("OneMinusSrcAlpha", "1", "1 - source alpha"),
            ("DstAlpha", "2", "Destination alpha"),
            ("OneMinusDstAlpha", "2", "1 - destination alpha"),
            ("SrcColor", "2", "Source color"),
            ("OneMinusSrcColor", "2", "1 - source color"),
            ("DstColor", "2", "Destination color"),
            ("OneMinusDstColor", "2", "1 - destination color"),
        ],
        "BlendOp" => &[
            ("Add", "0", "Add source and destination"),
            ("Sub", "0", "Subtract destination from source"),
            ("RevSub", "1", "Subtract source from destination"),
            ("Min", "1", "Component-wise minimum"),
            ("Max", "1", "Component-wise maximum"),
        ],
        "ColorMask" => &[
            ("RGBA", "0", "Write all channels (default)"),
            ("RGB", "0", "Write RGB only"),
            ("0", "0", "Disable all color writes (depth-only)"),
            ("R", "1", "Write Red channel"),
            ("G", "1", "Write Green channel"),
            ("B", "1", "Write Blue channel"),
            ("A", "1", "Write Alpha channel"),
        ],
        "AlphaToMask" => &[
            ("On", "0", "Enable Alpha-to-Coverage"),
            ("Off", "0", "Disable Alpha-to-Coverage"),
        ],
        "Conservative" => &[
            ("True", "0", "Enable conservative rasterization"),
            ("False", "0", "Disable conservative rasterization"),
        ],
        _ => &[],
    };
    list.iter()
        .map(|&(name, tier, desc)| {
            let code = format!("{cmd} {name}");
            make_item(name, KIND_ENUM_MEMBER, tier, Some(&code), Some(desc), Some(cmd))
        })
        .collect()
}

/// Post-process raw `ownself` completion results to match Rider's ShaderLab/HLSL ranking,
/// eliminate foreign-function local/parameter leakage, enrich `labelDetails` + syntax-highlighted
/// `hlsl` Markdown docs, and optimize for Winc's client-side filtering (`isIncomplete: false`).
pub fn enhance_completion(
    raw: Value,
    original_text: &str,
    pos: Position,
    is_shaderlab: bool,
) -> Value {
    let raw_items: Vec<Value> = match raw {
        Value::Array(items) => items,
        Value::Object(mut obj) => match obj.remove("items") {
            Some(Value::Array(items)) => items,
            _ => Vec::new(),
        },
        _ => Vec::new(),
    };

    let lines: Vec<&str> = original_text.split('\n').collect();
    let line_idx = pos.line as usize;
    let raw_line = lines.get(line_idx).copied().unwrap_or("");
    let line = raw_line.strip_suffix('\r').unwrap_or(raw_line);
    let (before, _after) = slice_before_cursor(line, pos.character);

    if in_comment(before) {
        return json!({ "isIncomplete": false, "items": [] });
    }

    let hlsl_mask = compute_hlsl_block_mask(&lines, is_shaderlab);
    let in_hlsl = hlsl_mask.get(line_idx).copied().unwrap_or(!is_shaderlab);

    let (before_ident, prefix) = trailing_ident(before);
    let is_member_access = before_ident.trim_end().ends_with('.');

    if is_member_access {
        return enhance_member_completion(raw_items, prefix);
    }

    if !in_hlsl {
        return enhance_shaderlab_completion(raw_items, prefix);
    }

    enhance_hlsl_scope_completion(raw_items, &lines, line_idx, before_ident, prefix)
}

/// Convert `detail` + existing `documentation` into a single `hlsl`-fenced Markdown
/// `documentation` object so Winc syntax-highlights code signatures in the completion card,
/// and remove `detail` so Winc does not render an uncolored duplicate header.
fn apply_colored_hlsl_doc(
    obj: &mut Map<String, Value>,
    signature_code: &str,
    extra_summary: Option<&str>,
) {
    let existing_doc = match obj.get("documentation") {
        Some(Value::String(s)) => s.trim().to_string(),
        Some(Value::Object(m)) => m
            .get("value")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim()
            .to_string(),
        _ => String::new(),
    };

    let sig = signature_code.trim();
    if sig.is_empty() && existing_doc.is_empty() && extra_summary.is_none() {
        return;
    }

    let summary = if !existing_doc.is_empty() {
        Some(existing_doc.as_str())
    } else {
        extra_summary
    };

    if !sig.is_empty() {
        obj.insert("documentation".into(), format_hlsl_doc(sig, summary));
    } else if let Some(s) = summary {
        obj.insert("documentation".into(), json!({ "kind": "markdown", "value": s }));
    }
    if obj.contains_key("labelDetails") {
        obj.remove("detail");
    }
}

fn enhance_member_completion(raw_items: Vec<Value>, prefix: &str) -> Value {
    let p_low = prefix.to_ascii_lowercase();
    let mut seen: HashSet<String> = HashSet::new();
    let mut out: Vec<Value> = Vec::with_capacity(raw_items.len());

    for item in raw_items {
        let Value::Object(mut obj) = item else {
            continue;
        };
        let Some(label) = obj.get("label").and_then(Value::as_str).map(str::to_string) else {
            continue;
        };
        if is_hidden_struct_macro(&label) {
            continue;
        }
        if !p_low.is_empty() && !is_subsequence(&p_low, &label) {
            continue;
        }
        if !seen.insert(label.clone()) {
            continue;
        }

        let kind = obj.get("kind").and_then(Value::as_u64).unwrap_or(KIND_FIELD);
        let tier = match kind {
            KIND_FIELD => "0",
            KIND_PROPERTY | KIND_METHOD | KIND_FUNCTION => "1",
            _ => "2",
        };
        obj.insert("sortText".into(), Value::String(make_sort_text(tier, &label)));

        let raw_detail = obj
            .get("detail")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim()
            .to_string();

        if !obj.contains_key("labelDetails") && !raw_detail.is_empty() {
            let d = raw_detail
                .strip_suffix(&label)
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .unwrap_or(&raw_detail);
            if !d.is_empty() {
                obj.insert("labelDetails".into(), json!({ "description": d }));
            }
        }
        if !raw_detail.is_empty() {
            let code = if raw_detail.contains(' ') {
                raw_detail.clone()
            } else {
                format!("{raw_detail} {label}")
            };
            apply_colored_hlsl_doc(&mut obj, &code, None);
        }
        out.push(Value::Object(obj));
    }

    out.sort_by(|a, b| {
        let sa = a.get("sortText").and_then(Value::as_str).unwrap_or("");
        let sb = b.get("sortText").and_then(Value::as_str).unwrap_or("");
        sa.cmp(sb)
    });

    json!({
        "isIncomplete": false,
        "items": out,
    })
}

fn enhance_shaderlab_completion(raw_items: Vec<Value>, prefix: &str) -> Value {
    let p_low = prefix.to_ascii_lowercase();
    let mut seen: HashSet<String> = HashSet::new();
    let mut out: Vec<Value> = Vec::with_capacity(raw_items.len());

    for item in raw_items {
        let Value::Object(mut obj) = item else {
            continue;
        };
        let Some(label) = obj.get("label").and_then(Value::as_str).map(str::to_string) else {
            continue;
        };
        if !p_low.is_empty() && !is_subsequence(&p_low, &label) {
            continue;
        }
        if !seen.insert(label.clone()) {
            continue;
        }
        let kind = obj.get("kind").and_then(Value::as_u64).unwrap_or(KIND_KEYWORD);
        let tier = match kind {
            KIND_KEYWORD => "0",
            KIND_SNIPPET | KIND_CLASS | KIND_STRUCT => "1",
            _ => "2",
        };
        obj.insert("sortText".into(), Value::String(make_sort_text(tier, &label)));
        out.push(Value::Object(obj));
    }

    out.sort_by(|a, b| {
        let sa = a.get("sortText").and_then(Value::as_str).unwrap_or("");
        let sb = b.get("sortText").and_then(Value::as_str).unwrap_or("");
        sa.cmp(sb)
    });

    json!({
        "isIncomplete": false,
        "items": out,
    })
}

pub fn call_snippets(result: &mut Value, text: &str, pos: Position) {
    let offset = crate::protocol::utf16_pos_to_byte_offset(text, pos.line as usize, pos.character as usize);
    if text[offset..].trim_start().starts_with('(') {
        return;
    }
    let Some(items) = result["items"].as_array_mut() else { return };
    for item in items {
        if item["kind"].as_u64() != Some(KIND_FUNCTION) { continue; }
        let Some(label) = item["label"].as_str() else { continue };
        if !label.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_') { continue; }
        let key = if item["textEdit"].is_object() { "/textEdit/newText" } else { "/insertText" };
        let existing = item.pointer(key).and_then(Value::as_str).unwrap_or(label);
        if existing != label { continue; }
        let detail = item.pointer("/labelDetails/detail").and_then(Value::as_str);
        let empty = detail.and_then(|d| d.strip_prefix('(')?.strip_suffix(')'))
            .is_some_and(|args| matches!(args.trim(), "" | "void"));
        let snippet = if empty { format!("{label}()$0") } else { format!("{label}($0)") };
        if key == "/insertText" {
            item["insertText"] = Value::String(snippet);
        } else {
            item["textEdit"]["newText"] = Value::String(snippet);
        }
        item["insertTextFormat"] = json!(2);
    }
}

pub fn signature_vars(prefix: &str) -> HashMap<String, String> {
    let lines: Vec<_> = prefix.split('\n').collect();
    extract_hlsl_local_scope(&lines, lines.len() - 1).vars
}

struct LocalScope {
    /// Local variable & parameter name -> declared type string
    vars: HashMap<String, String>,
    /// Last byte offset inside enclosing function body where each local was referenced
    last_used: HashMap<String, usize>,
}

struct FileSymbols {
    globals: HashSet<String>,
    functions: HashSet<String>,
    structs: HashSet<String>,
    used_idents: HashSet<String>,
}

fn enhance_hlsl_scope_completion(
    raw_items: Vec<Value>,
    lines: &[&str],
    line_idx: usize,
    before_ident: &str,
    prefix: &str,
) -> Value {
    let p_low = prefix.to_ascii_lowercase();
    let local_scope = extract_hlsl_local_scope(lines, line_idx);
    let file_syms = extract_file_symbols(lines);
    let expected_type = extract_expected_assign_type(before_ident, &local_scope.vars);

    let mut dedup: HashMap<String, Value> = HashMap::with_capacity(raw_items.len());

    for item in raw_items {
        let Value::Object(mut obj) = item else {
            continue;
        };
        let Some(label) = obj.get("label").and_then(Value::as_str).map(str::to_string) else {
            continue;
        };
        if label.is_empty() || is_include_guard_macro(&label) {
            continue;
        }
        if !p_low.is_empty() && !is_subsequence(&p_low, &label) {
            continue;
        }

        let kind = obj.get("kind").and_then(Value::as_u64).unwrap_or(0);
        let detail = obj
            .get("detail")
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim()
            .to_string();

        if kind == KIND_VARIABLE
            && is_foreign_function_local(&label, &detail, &local_scope.vars, &file_syms.globals)
        {
            continue;
        }

        let tier = classify_hlsl_tier(
            &label,
            kind,
            &detail,
            &local_scope,
            &file_syms,
            expected_type.as_deref(),
        );
        obj.insert("sortText".into(), Value::String(make_sort_text(&tier, &label)));

        if !obj.contains_key("labelDetails") {
            if let Some(ld) = build_hlsl_label_details(&label, kind, &detail, &local_scope.vars) {
                obj.insert("labelDetails".into(), ld);
            }
        }

        if !detail.is_empty() {
            apply_colored_hlsl_doc(&mut obj, &detail, None);
        } else if let Some(ty) = local_scope.vars.get(&label) {
            apply_colored_hlsl_doc(&mut obj, &format!("{ty} {label}"), None);
        }

        match dedup.get(&label) {
            Some(existing) => {
                let ex_sort = existing
                    .get("sortText")
                    .and_then(Value::as_str)
                    .unwrap_or("~");
                let new_sort = obj.get("sortText").and_then(Value::as_str).unwrap_or("~");
                if new_sort < ex_sort {
                    dedup.insert(label, Value::Object(obj));
                }
            }
            None => {
                dedup.insert(label, Value::Object(obj));
            }
        }
    }

    for (var_name, var_type) in &local_scope.vars {
        if !p_low.is_empty() && !is_subsequence(&p_low, var_name) {
            continue;
        }
        if !dedup.contains_key(var_name) {
            let tier = local_var_tier(var_name, &local_scope, expected_type.as_deref());
            let sig = format!("{var_type} {var_name}");
            dedup.insert(
                var_name.clone(),
                make_item(var_name, KIND_VARIABLE, &tier, Some(&sig), None, Some(var_type)),
            );
        }
    }

    for &kw in HLSL_KEYWORDS {
        if !p_low.is_empty() && !kw.to_ascii_lowercase().starts_with(&p_low) {
            continue;
        }
        if !dedup.contains_key(kw) {
            let desc = if is_hlsl_type_keyword(kw) {
                "type"
            } else {
                "keyword"
            };
            dedup.insert(
                kw.to_string(),
                make_item(kw, KIND_KEYWORD, "2", Some(kw), None, Some(desc)),
            );
        }
    }
    for &intr in HLSL_INTRINSICS {
        if !p_low.is_empty() && !intr.to_ascii_lowercase().starts_with(&p_low) {
            continue;
        }
        if !dedup.contains_key(intr) {
            dedup.insert(
                intr.to_string(),
                make_item(
                    intr,
                    KIND_FUNCTION,
                    "2",
                    Some(intr),
                    Some("HLSL intrinsic"),
                    Some("intrinsic"),
                ),
            );
        }
    }

    let mut items: Vec<Value> = dedup.into_values().collect();
    let has_upper = prefix.bytes().any(|b| b.is_ascii_uppercase());
    items.sort_by(|a, b| {
        if !p_low.is_empty() {
            let la = a.get("label").and_then(Value::as_str).unwrap_or("");
            let lb = b.get("label").and_then(Value::as_str).unwrap_or("");
            let pa = prefix_match_bucket(la, prefix, &p_low, has_upper);
            let pb = prefix_match_bucket(lb, prefix, &p_low, has_upper);
            if pa != pb {
                return pa.cmp(&pb);
            }
        }
        let sa = a.get("sortText").and_then(Value::as_str).unwrap_or("");
        let sb = b.get("sortText").and_then(Value::as_str).unwrap_or("");
        sa.cmp(sb)
    });

    if items.len() > 256 {
        items.truncate(256);
    }

    json!({
        "isIncomplete": false,
        "items": items,
    })
}

fn local_var_tier(
    var_name: &str,
    local_scope: &LocalScope,
    expected_type: Option<&str>,
) -> String {
    if let (Some(exp), Some(actual)) = (expected_type, local_scope.vars.get(var_name)) {
        if actual == exp {
            return "!0".to_string();
        }
    }
    if let Some(&offset) = local_scope.last_used.get(var_name) {
        return format!("!2{:08}", 99_999_999usize.saturating_sub(offset));
    }
    "0".to_string()
}

fn classify_hlsl_tier(
    label: &str,
    kind: u64,
    detail: &str,
    local_scope: &LocalScope,
    file_syms: &FileSymbols,
    expected_type: Option<&str>,
) -> String {
    if local_scope.vars.contains_key(label) {
        return local_var_tier(label, local_scope, expected_type);
    }

    if file_syms.globals.contains(label)
        || file_syms.functions.contains(label)
        || file_syms.structs.contains(label)
    {
        return "1".to_string();
    }

    if kind == KIND_KEYWORD || HLSL_KEYWORDS.contains(&label) || is_hlsl_intrinsic(label) {
        return "2".to_string();
    }

    if UNITY_BUILTIN_GLOBALS.contains(&label) || UNITY_CORE_MACROS.contains(&label) {
        return "2.4".to_string();
    }

    let is_macro = kind == KIND_SNIPPET || detail.starts_with("#define");
    if !is_macro
        && (kind == KIND_FUNCTION
            || kind == KIND_METHOD
            || kind == KIND_STRUCT
            || kind == KIND_CLASS
            || kind == KIND_VARIABLE)
        && file_syms.used_idents.contains(label)
    {
        return "2.7".to_string();
    }

    if kind == KIND_FUNCTION
        || kind == KIND_METHOD
        || kind == KIND_STRUCT
        || kind == KIND_CLASS
        || (kind == KIND_VARIABLE && (label.starts_with('_') || label.starts_with("unity_")))
    {
        return "3".to_string();
    }

    if is_macro || kind == KIND_CONSTANT {
        if label.starts_with("__") || label.len() > 36 {
            return "5".to_string();
        }
        return "4".to_string();
    }

    "4".to_string()
}

fn build_hlsl_label_details(
    label: &str,
    kind: u64,
    detail: &str,
    local_vars: &HashMap<String, String>,
) -> Option<Value> {
    if let Some(ty) = local_vars.get(label) {
        return Some(json!({ "description": ty }));
    }
    if is_hlsl_intrinsic(label) {
        return Some(json!({ "description": "intrinsic" }));
    }
    if kind == KIND_KEYWORD || HLSL_KEYWORDS.contains(&label) {
        let d = if is_hlsl_type_keyword(label) {
            "type"
        } else {
            "keyword"
        };
        return Some(json!({ "description": d }));
    }
    if kind == KIND_STRUCT || kind == KIND_CLASS {
        return Some(json!({ "description": "struct" }));
    }
    if detail.is_empty() {
        return None;
    }

    if kind == KIND_FUNCTION || kind == KIND_METHOD {
        // Parse `float4 TransformObjectToHClip(float3 positionOS)` -> detail `(float3 positionOS)`, description `float4`
        if let Some(open) = detail.find('(') {
            let before_paren = detail[..open].trim();
            let params = detail[open..].trim();
            let ret_type = before_paren
                .strip_suffix(label)
                .map(str::trim)
                .unwrap_or("");
            let mut ld = Map::new();
            if params.len() <= 64 {
                ld.insert("detail".into(), Value::String(params.to_string()));
            } else {
                ld.insert("detail".into(), Value::String("(...)".to_string()));
            }
            if !ret_type.is_empty() {
                ld.insert("description".into(), Value::String(ret_type.to_string()));
            }
            if !ld.is_empty() {
                return Some(Value::Object(ld));
            }
        }
    }

    if detail.starts_with("#define ") {
        return Some(json!({ "description": "macro" }));
    }

    if kind == KIND_VARIABLE || kind == KIND_FIELD || kind == KIND_CONSTANT {
        // Parse `MmdDepthVaryings output` -> description `MmdDepthVaryings`
        let ty = detail
            .strip_suffix(label)
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .unwrap_or(detail);
        if ty.len() <= 40 {
            return Some(json!({ "description": ty }));
        }
    }

    None
}

fn is_hidden_struct_macro(label: &str) -> bool {
    matches!(
        label,
        "UNITY_VERTEX_INPUT_INSTANCE_ID"
            | "UNITY_VERTEX_OUTPUT_STEREO"
            | "UNITY_VERTEX_INPUT_INSTANCE_ID_DECL"
            | "UNITY_STEREO_INSTANCING_ENABLED"
            | "INTERNAL_DATA"
    )
}

fn is_include_guard_macro(label: &str) -> bool {
    label.ends_with("_INCLUDED")
        || label.ends_with("_HLSL")
        || label.ends_with("_HLSLI")
        || label.ends_with("_CGINC")
        || label.ends_with("_H_INCLUDED")
}

fn is_hlsl_type_keyword(kw: &str) -> bool {
    kw.starts_with("float")
        || kw.starts_with("half")
        || kw.starts_with("real")
        || kw.starts_with("int")
        || kw.starts_with("uint")
        || kw.starts_with("bool")
        || kw.starts_with("Texture")
        || kw.starts_with("Sampler")
        || matches!(kw, "double" | "dword" | "void" | "matrix" | "vector")
}

/// Detect whether a `kind == Variable` item returned by `ownself` is a leaked local variable
/// or parameter from some unrelated function (e.g. inside PackageCache URP headers).
fn is_foreign_function_local(
    label: &str,
    detail: &str,
    local_vars: &HashMap<String, String>,
    file_globals: &HashSet<String>,
) -> bool {
    if local_vars.contains_key(label) || file_globals.contains(label) {
        return false;
    }
    // Parameter qualifiers in `detail` (`out DBufferType1 outDBuffer1`, `inout ...`, `in ...`)
    // are guaranteed foreign function parameters because our own parameters are already in `local_vars`.
    if detail.starts_with("out ")
        || detail.starts_with("inout ")
        || detail.starts_with("in ")
    {
        return true;
    }
    // Keep Unity shader properties, Unity built-in globals, samplers, and ALL_CAPS constants.
    if label.starts_with('_')
        || label.starts_with("unity_")
        || label.starts_with("UNITY_")
        || label.starts_with("glstate_")
        || label.starts_with("hlslcc_")
        || label.starts_with("sampler_")
        || label.starts_with("sampler")
    {
        return false;
    }
    if label.len() >= 2
        && label
            .bytes()
            .all(|b| b.is_ascii_uppercase() || b.is_ascii_digit() || b == b'_')
    {
        return false;
    }
    // Keep static/const/buffer/texture globals declared in included headers
    if detail.contains("static ")
        || detail.contains("const ")
        || detail.contains("Texture")
        || detail.contains("Sampler")
        || detail.contains("Buffer")
        || detail.contains("cbuffer")
    {
        return false;
    }
    // Otherwise it's a camelCase/lowercase local variable from another function (e.g. `invOmegaP`)
    true
}

/// Extract local variables and parameters in the enclosing HLSL function above `line_idx`.
fn extract_hlsl_local_scope(lines: &[&str], line_idx: usize) -> LocalScope {
    let mut vars: HashMap<String, String> = HashMap::new();
    let mut last_used: HashMap<String, usize> = HashMap::new();

    // 1. Walk backward to locate enclosing function's opening `{`
    let search_start = line_idx.saturating_sub(250);
    let mut depth: i32 = 0;
    let mut func_open_line: Option<usize> = None;

    for i in (search_start..=line_idx).rev() {
        let code = lines[i].split("//").next().unwrap_or("");
        for ch in code.chars().rev() {
            if ch == '}' {
                depth += 1;
            } else if ch == '{' {
                if depth == 0 {
                    // Check if this `{` belongs to a function definition (has `)` on this line or previous few lines)
                    if looks_like_function_open(lines, i) {
                        func_open_line = Some(i);
                        break;
                    }
                    // Otherwise it's an inner `if`/`for` block `{`; keep going outward!
                } else {
                    depth -= 1;
                }
            }
        }
        if func_open_line.is_some() {
            break;
        }
    }

    let Some(open_line) = func_open_line else {
        return LocalScope { vars, last_used };
    };

    // 2. Parse parameter list from the function header (isolated after any preceding `}` or `;`)
    let hdr_start = open_line.saturating_sub(6);
    let mut hdr_raw = String::new();
    for l in &lines[hdr_start..=open_line] {
        hdr_raw.push_str(l.split("//").next().unwrap_or(""));
        hdr_raw.push(' ');
    }
    let before_brace = hdr_raw.rsplit_once('{').map(|(a, _)| a).unwrap_or(&hdr_raw);
    let hdr = before_brace
        .rsplit_once([';', '}', '{'])
        .map(|(_, tail)| tail)
        .unwrap_or(before_brace);
    if let (Some(p_open), Some(p_close)) = (hdr.find('('), hdr.rfind(')')) {
        if p_open < p_close {
            parse_param_list(&hdr[p_open + 1..p_close], &mut vars);
        }
    }

    // 3. Scan local declarations inside function body from `open_line` up to `line_idx`
    let mut body_offset = 0usize;
    for line in lines.iter().take(line_idx).skip(open_line + 1) {
        let code = line.split("//").next().unwrap_or("").trim();
        parse_local_decl_line(code, &mut vars);
        // Track identifier recency for locals already declared
        let bytes = code.as_bytes();
        let mut k = 0;
        while k < bytes.len() {
            if bytes[k].is_ascii_alphabetic() || bytes[k] == b'_' {
                let s = k;
                while k < bytes.len() && (bytes[k].is_ascii_alphanumeric() || bytes[k] == b'_')
                {
                    k += 1;
                }
                let ident = &code[s..k];
                if vars.contains_key(ident) {
                    last_used.insert(ident.to_string(), body_offset + s);
                }
            } else {
                k += 1;
            }
        }
        body_offset += code.len() + 1;
    }

    LocalScope { vars, last_used }
}

fn prefix_match_bucket(label: &str, prefix: &str, p_low: &str, has_upper: bool) -> u8 {
    if has_upper && label.starts_with(prefix) {
        return 0;
    }
    let l_low = label.to_ascii_lowercase();
    if l_low.starts_with(p_low) {
        if has_upper { 1 } else { 0 }
    } else if l_low.contains(p_low) {
        2
    } else {
        3
    }
}

fn looks_like_function_open(lines: &[&str], brace_line: usize) -> bool {
    let start = brace_line.saturating_sub(5);
    let mut snippet = String::new();
    for l in &lines[start..=brace_line] {
        snippet.push_str(l.split("//").next().unwrap_or(""));
        snippet.push(' ');
    }
    let before_brace = snippet.rsplit_once('{').map(|(a, _)| a).unwrap_or("").trim();
    // Isolate just the current declaration after any preceding statement/struct terminator
    let header = before_brace
        .rsplit_once([';', '}', '{'])
        .map(|(_, tail)| tail)
        .unwrap_or(before_brace)
        .trim();
    if header.is_empty() {
        return false;
    }
    // Reject control-flow headers & struct/cbuffer headers
    let first_word = header
        .split(|c: char| !c.is_ascii_alphanumeric() && c != '_')
        .find(|w| !w.is_empty())
        .unwrap_or("");
    if matches!(
        first_word,
        "if" | "else"
            | "for"
            | "while"
            | "switch"
            | "do"
            | "struct"
            | "cbuffer"
            | "Pass"
            | "SubShader"
            | "Shader"
    ) {
        return false;
    }
    // A function header has `)` (optionally followed by `: SEMANTIC`) right before `{`
    if let Some(close_paren) = header.rfind(')') {
        let tail = header[close_paren + 1..].trim();
        let tail_ok = tail.is_empty() || tail.starts_with(':');
        if tail_ok {
            let before_paren = header[..close_paren].trim();
            // Reject `if (...)`, `for (...)`, `while (...)` on same line
            if let Some(open_paren) = before_paren.rfind('(') {
                let fn_tok = before_paren[..open_paren]
                    .split_whitespace()
                    .last()
                    .unwrap_or("");
                return !matches!(fn_tok, "if" | "for" | "while" | "switch" | "catch");
            }
        }
    }
    false
}

fn parse_param_list(params: &str, out: &mut HashMap<String, String>) {
    for raw_param in params.split(',') {
        // Strip `: SEMANTIC` and `= default`
        let clean = raw_param
            .split(':')
            .next()
            .unwrap_or("")
            .split('=')
            .next()
            .unwrap_or("")
            .trim();
        let toks: Vec<&str> = clean
            .split_whitespace()
            .filter(|t| {
                !matches!(
                    *t,
                    "in" | "out"
                        | "inout"
                        | "uniform"
                        | "const"
                        | "nointerpolation"
                        | "centroid"
                        | "linear"
                        | "noperspective"
                        | "sample"
                )
            })
            .collect();
        if toks.len() >= 2 {
            let ty = toks[toks.len() - 2];
            let name = toks[toks.len() - 1].trim_end_matches(['[', ']']);
            if is_valid_ident(ty) && is_valid_ident(name) {
                out.insert(name.to_string(), ty.to_string());
            }
        }
    }
}

fn parse_local_decl_line(code: &str, out: &mut HashMap<String, String>) {
    if code.is_empty()
        || code.starts_with('#')
        || code.starts_with("return ")
        || code.starts_with("else")
        || code.starts_with("break")
        || code.starts_with("continue")
        || code.starts_with("discard")
    {
        return;
    }

    // Handle `ZERO_INITIALIZE(Type, name);`
    if let Some(rest) = code.strip_prefix("ZERO_INITIALIZE(") {
        if let Some(inside) = rest.split(')').next() {
            let parts: Vec<&str> = inside.split(',').map(str::trim).collect();
            if parts.len() == 2 && is_valid_ident(parts[0]) && is_valid_ident(parts[1]) {
                out.insert(parts[1].to_string(), parts[0].to_string());
                return;
            }
        }
    }

    // Handle `for (int i = 0; ...)`
    let stmt = if let Some(rest) = code.strip_prefix("for") {
        let rest = rest.trim_start();
        if let Some(inner) = rest.strip_prefix('(') {
            inner.split(';').next().unwrap_or("").trim()
        } else {
            return;
        }
    } else {
        code.trim_end_matches(';').trim()
    };

    // Split LHS before `=`
    let lhs = stmt.split('=').next().unwrap_or("").trim();
    // Reject calls or member assignments before `=`
    if lhs.contains('(') || lhs.contains('.') || lhs.contains("->") {
        return;
    }

    let toks: Vec<&str> = lhs
        .split_whitespace()
        .filter(|t| !matches!(*t, "const" | "static" | "uniform" | "precise" | "volatile"))
        .collect();
    if toks.len() == 2 && is_valid_ident(toks[0]) && is_valid_ident(toks[1])
        && !matches!(
            toks[0],
            "return" | "case" | "goto" | "struct" | "typedef" | "delete" | "new"
        ) {
        out.insert(toks[1].to_string(), toks[0].to_string());
    }
}

fn extract_expected_assign_type(
    before_ident: &str,
    local_vars: &HashMap<String, String>,
) -> Option<String> {
    let trimmed = before_ident.trim_end();
    if !trimmed.ends_with('=') || trimmed.ends_with("==") || trimmed.ends_with("!=") || trimmed.ends_with("<=") || trimmed.ends_with(">=") {
        return None;
    }
    let lhs = trimmed[..trimmed.len() - 1].trim_end();
    let toks: Vec<&str> = lhs
        .split_whitespace()
        .filter(|t| !matches!(*t, "const" | "static" | "uniform"))
        .collect();
    if toks.len() >= 2 && is_valid_ident(toks[toks.len() - 2]) && is_valid_ident(toks[toks.len() - 1])
    {
        return Some(toks[toks.len() - 2].to_string());
    }
    if let Some(&last) = toks.last() {
        if let Some(ty) = local_vars.get(last) {
            return Some(ty.clone());
        }
    }
    None
}

fn extract_file_symbols(lines: &[&str]) -> FileSymbols {
    let mut globals = HashSet::new();
    let mut functions = HashSet::new();
    let mut structs = HashSet::new();
    let mut used_idents = HashSet::new();
    let mut brace_depth: i32 = 0;

    for raw in lines {
        let code = raw.split("//").next().unwrap_or("");
        let trimmed = code.trim();

        // Collect all identifiers used anywhere in the file for affinity boost
        let bytes = code.as_bytes();
        let mut k = 0;
        while k < bytes.len() {
            if bytes[k].is_ascii_alphabetic() || bytes[k] == b'_' {
                let s = k;
                while k < bytes.len() && (bytes[k].is_ascii_alphanumeric() || bytes[k] == b'_') {
                    k += 1;
                }
                used_idents.insert(code[s..k].to_string());
            } else {
                k += 1;
            }
        }

        if let Some(rest) = trimmed.strip_prefix("struct ") {
            if let Some(name) = rest
                .split(|c: char| c.is_whitespace() || c == '{' || c == ':')
                .find(|s| !s.is_empty())
            {
                if is_valid_ident(name) {
                    structs.insert(name.to_string());
                }
            }
        }

        // TEXTURE2D(_BaseMap); / SAMPLER(sampler_BaseMap);
        for macro_head in [
            "TEXTURE2D(",
            "TEXTURE2D_X(",
            "TEXTURE2D_ARRAY(",
            "TEXTURE3D(",
            "TEXTURECUBE(",
            "SAMPLER(",
            "SAMPLER_CMP(",
        ] {
            if let Some(rest) = trimmed.strip_prefix(macro_head) {
                if let Some(arg) = rest.split(')').next() {
                    let arg = arg.trim();
                    if is_valid_ident(arg) {
                        globals.insert(arg.to_string());
                    }
                }
            }
        }

        // Global / CBUFFER uniforms (`float4 _BaseColor;`, `half _Cutoff;`)
        if trimmed.ends_with(';') && !trimmed.contains('(') {
            let lhs = trimmed
                .trim_end_matches(';')
                .split('=')
                .next()
                .unwrap_or("")
                .trim();
            let toks: Vec<&str> = lhs.split_whitespace().collect();
            if let Some(&name) = toks.last() {
                if toks.len() >= 2 && (name.starts_with('_') || brace_depth == 0) && is_valid_ident(name) {
                    globals.insert(name.to_string());
                }
            }
        }

        // Top-level function definitions (`float4 MmdDepthVertex(...)`)
        if brace_depth == 0 && !trimmed.starts_with('#') && !trimmed.ends_with(';') {
            if let Some(open) = trimmed.find('(') {
                let head = trimmed[..open].trim();
                let toks: Vec<&str> = head.split_whitespace().collect();
                if toks.len() >= 2 {
                    let fn_name = toks[toks.len() - 1];
                    if is_valid_ident(fn_name)
                        && !matches!(fn_name, "if" | "for" | "while" | "switch" | "CBUFFER_START")
                    {
                        functions.insert(fn_name.to_string());
                    }
                }
            }
        }

        for ch in code.chars() {
            if ch == '{' {
                brace_depth += 1;
            } else if ch == '}' {
                brace_depth = (brace_depth - 1).max(0);
            }
        }
    }

    FileSymbols {
        globals,
        functions,
        structs,
        used_idents,
    }
}

fn extract_file_defines(text: &str) -> Vec<String> {
    let mut out = Vec::new();
    for raw in text.lines() {
        let t = raw.trim_start();
        if let Some(rest) = t.strip_prefix("#define ") {
            if let Some(name) = rest
                .trim_start()
                .split(|c: char| c.is_whitespace() || c == '(')
                .next()
            {
                if is_valid_ident(name) {
                    out.push(name.to_string());
                }
            }
        }
    }
    out
}

fn is_valid_ident(s: &str) -> bool {
    let bytes = s.as_bytes();
    !bytes.is_empty()
        && (bytes[0].is_ascii_alphabetic() || bytes[0] == b'_')
        && bytes
            .iter()
            .all(|&b| b.is_ascii_alphanumeric() || b == b'_')
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::shaderlab::{KeywordGroup, ShaderIndex};
    use std::path::PathBuf;

    #[test]
    fn filters_foreign_locals_and_ranks_rider_order() {
        let src = "\
CBUFFER_START(UnityPerMaterial)
    float4 _BaseColor;
CBUFFER_END

struct MmdDepthAttributes {
    float4 positionOS : POSITION;
};

float4 MmdDepthVertex(MmdDepthAttributes input) : SV_POSITION {
    float4 output = input.positionOS;
    return out
}";
        let raw = json!({
            "isIncomplete": false,
            "items": [
                { "label": "outDBuffer1", "kind": 6, "detail": "out DBufferType1 outDBuffer1" },
                { "label": "outDBuffer2", "kind": 6, "detail": "out DBufferType2 outDBuffer2" },
                { "label": "invOmegaP", "kind": 6, "detail": "real invOmegaP" },
                { "label": "UNITY_IBL_HLSL_INCLUDED", "kind": 15, "detail": "#define UNITY_IBL_HLSL_INCLUDED" },
                { "label": "output", "kind": 6, "detail": "float4 output" },
                { "label": "out", "kind": 14 }
            ]
        });
        let res = enhance_completion(
            raw,
            src,
            Position {
                line: 10,
                character: 14,
            },
            false,
        );
        let items = res["items"].as_array().unwrap();
        let labels: Vec<&str> = items
            .iter()
            .filter_map(|i| i.get("label").and_then(Value::as_str))
            .collect();
        assert!(!labels.contains(&"outDBuffer1"), "foreign out param leaked: {labels:?}");
        assert!(!labels.contains(&"outDBuffer2"), "foreign out param leaked: {labels:?}");
        assert!(!labels.contains(&"invOmegaP"), "foreign local leaked: {labels:?}");
        assert!(!labels.contains(&"UNITY_IBL_HLSL_INCLUDED"), "include guard leaked: {labels:?}");
        assert_eq!(labels[0], "output", "local var must rank #1, got {labels:?}");
        assert!(labels.contains(&"out"), "keyword `out` must be kept: {labels:?}");
        assert_eq!(res["isIncomplete"], Value::Bool(false));
    }

    #[test]
    fn provides_hlsl_semantics_after_colon() {
        let src = "\
struct Attributes {
    float4 positionOS :\x20
};";
        let idx = ShaderIndex::default();
        let res = try_local_completion(
            src,
            Position {
                line: 1,
                character: 24,
            },
            false,
            Path::new("/tmp/Test.hlsl"),
            &idx,
            None,
            &HashSet::new(),
        )
        .expect("should handle semantic position");
        let labels: Vec<&str> = res["items"]
            .as_array()
            .unwrap()
            .iter()
            .filter_map(|i| i.get("label").and_then(Value::as_str))
            .collect();
        assert!(labels.contains(&"POSITION"));
        assert!(labels.contains(&"NORMAL"));
        assert!(labels.contains(&"TEXCOORD0"));
        assert!(labels.contains(&"SV_POSITION"));
    }

    #[test]
    fn does_not_trigger_semantics_in_ternary() {
        let src = "float f(bool c) { return c ? 1.0 : ";
        let idx = ShaderIndex::default();
        let res = try_local_completion(
            src,
            Position {
                line: 0,
                character: src.len() as u32,
            },
            false,
            Path::new("/tmp/Test.hlsl"),
            &idx,
            None,
            &HashSet::new(),
        );
        assert!(res.is_none());
    }

    #[test]
    fn provides_pragma_and_variant_keyword_completions() {
        let idx = ShaderIndex::default();
        let ctx = ShaderContext {
            id: "Lit.shader:DepthOnly:1".into(),
            label: "Lit.shader:DepthOnly".into(),
            shader_path: PathBuf::from("/tmp/Lit.shader"),
            pass_name: "DepthOnly".into(),
            block_start_line: 0,
            block_end_line: 10,
            target: 45,
            entry_points: vec![],
            keyword_groups: vec![KeywordGroup {
                directive: "shader_feature_local".into(),
                local: true,
                keywords: vec!["_".into(), "_ALPHATEST_ON".into()],
                has_underscore: true,
            }],
            host_macros: Default::default(),
            preamble_includes: vec![],
        };

        let src_pragma = "\
Shader \"X\" {
    SubShader {
        Pass {
            HLSLPROGRAM
            #pragma\x20
            ENDHLSL
        }
    }
}";
        let res_p = try_local_completion(
            src_pragma,
            Position {
                line: 4,
                character: 20,
            },
            true,
            Path::new("/tmp/Lit.shader"),
            &idx,
            Some(&ctx),
            &HashSet::new(),
        )
        .expect("pragma directives");
        let p_labels: Vec<&str> = res_p["items"]
            .as_array()
            .unwrap()
            .iter()
            .filter_map(|i| i.get("label").and_then(Value::as_str))
            .collect();
        assert!(p_labels.contains(&"vertex"));
        assert!(p_labels.contains(&"shader_feature_local"));

        let src_if = "#if defined(_";
        let res_if = try_local_completion(
            src_if,
            Position {
                line: 0,
                character: src_if.len() as u32,
            },
            false,
            Path::new("/tmp/DepthOnlyPass.hlsl"),
            &idx,
            Some(&ctx),
            &HashSet::from(["_ALPHATEST_ON".to_string()]),
        )
        .expect("macro condition");
        let if_labels: Vec<&str> = res_if["items"]
            .as_array()
            .unwrap()
            .iter()
            .filter_map(|i| i.get("label").and_then(Value::as_str))
            .collect();
        assert_eq!(if_labels[0], "_ALPHATEST_ON");
    }

    #[test]
    fn member_completion_preserves_struct_fields_and_filters_macros() {
        let src = "float4 f(V input) { return input.";
        let raw = json!({
            "isIncomplete": true,
            "items": [
                { "label": "uv", "kind": 5, "detail": "float2" },
                { "label": "UNITY_VERTEX_OUTPUT_STEREO", "kind": 5 },
                { "label": "positionOS", "kind": 5, "detail": "float4" }
            ]
        });
        let res = enhance_completion(
            raw,
            src,
            Position {
                line: 0,
                character: src.len() as u32,
            },
            false,
        );
        let items = res["items"].as_array().unwrap();
        let labels: Vec<&str> = items
            .iter()
            .filter_map(|i| i.get("label").and_then(Value::as_str))
            .collect();
        assert_eq!(labels, vec!["positionOS", "uv"]);
        assert_eq!(items[0]["labelDetails"]["description"], "float4");
        assert!(items[0]["documentation"]["value"]
            .as_str()
            .unwrap()
            .starts_with("```hlsl\n"));
        assert!(items[0].get("detail").is_none());
        assert_eq!(res["isIncomplete"], Value::Bool(false));
    }

    #[test]
    fn preprocessor_directives_and_if_defined_completion() {
        let idx = ShaderIndex::default();
        let res_hash = try_local_completion(
            "#ifd",
            Position { line: 0, character: 4 },
            false,
            Path::new("/tmp/Test.hlsl"),
            &idx,
            None,
            &HashSet::new(),
        )
        .expect("preprocessor directive");
        let labels: Vec<&str> = res_hash["items"]
            .as_array()
            .unwrap()
            .iter()
            .filter_map(|i| i.get("label").and_then(Value::as_str))
            .collect();
        assert!(labels.contains(&"ifdef"));
        assert!(labels.contains(&"if defined"));

        let res_def = try_local_completion(
            "#if d",
            Position { line: 0, character: 5 },
            false,
            Path::new("/tmp/Test.hlsl"),
            &idx,
            None,
            &HashSet::new(),
        )
        .expect("if defined");
        let first = &res_def["items"].as_array().unwrap()[0];
        assert_eq!(first["label"], "defined");
        assert_eq!(first["insertText"], "defined(${1:KEYWORD})$0");
        assert_eq!(first["insertTextFormat"], 2);
    }

    #[test]
    fn completion_docs_use_hlsl_markdown_fence_without_plain_detail() {
        let raw = json!({
            "isIncomplete": false,
            "items": [
                {
                    "label": "MixFog",
                    "kind": 3,
                    "detail": "real3 MixFog(real3 fragColor, real fogFactor)"
                }
            ]
        });
        let res = enhance_completion(
            raw,
            "half4 f() { MixF",
            Position { line: 0, character: 16 },
            false,
        );
        let item = res["items"]
            .as_array()
            .unwrap()
            .iter()
            .find(|i| i["label"] == "MixFog")
            .expect("MixFog item");
        assert!(item.get("detail").is_none());
        assert!(item["documentation"]["value"]
            .as_str()
            .unwrap()
            .contains("```hlsl\nreal3 MixFog(real3 fragColor, real fogFactor)\n```"));
    }
}

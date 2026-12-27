//! A bounded working set for one active projection. A fingerprint can only
//! nominate a file: always verify the full declaration against its source.
use super::{clean, declarations, Overload};
use crate::{
    project_source, shaderlab::parse_hlsl_directives, DocState, ShaderIndex, UnityWorkspace,
};
use std::{
    borrow::Cow,
    collections::{HashMap, HashSet},
    path::{Path, PathBuf},
};

#[derive(Default)]
pub(super) struct Lookup {
    pub declarations: Vec<Overload>,
    pub uncertain: bool,
}

struct Header {
    size: usize,
    includes: Edges,
    names: Vec<u32>,
}

#[derive(Default)]
struct Edges {
    paths: Vec<PathBuf>,
    unresolved: bool,
}

fn includes(ws: &UnityWorkspace, path: &Path, text: &str) -> Edges {
    let mut edges = Edges::default();
    if text.contains('#') {
        for edge in parse_hlsl_directives(ws, path, text, 0).0 {
            if let Some(p) = edge.resolved {
                edges.paths.push(p)
            } else if !edge.raw.starts_with("UnityPlatforms/")
                && !edge
                    .raw
                    .strip_prefix("Packages/")
                    .and_then(|p| p.split_once('/'))
                    .is_some_and(|(package, _)| {
                        !ws.package_roots
                            .contains_key(&format!("Packages/{package}"))
                    })
            {
                // URP references optional platform SDKs and absent packages.
                // Unresolved project headers still require semantic fallback.
                edges.unresolved = true;
            }
        }
    }
    edges
}

// Call names in call_at are ASCII. Index all parenthesized identifiers,
// including calls, to avoid parsing every declaration at first use.
fn fingerprint(name: &str) -> u32 {
    name.bytes()
        .fold(2166136261, |h, b| (h ^ u32::from(b)).wrapping_mul(16777619))
}

fn names(text: &str) -> Vec<u32> {
    let mut keys = Vec::new();
    // Comments between a name and '(' can be treated as extra candidates.
    // Defer comment removal and regex work to positive files only.
    for (i, _) in text
        .match_indices('(')
        .chain(text.match_indices("/*"))
        .chain(text.match_indices("//"))
    {
        let name = super::identifier_before(&text[..i]);
        if !name.is_empty() {
            keys.push(fingerprint(name));
        }
    }
    keys.sort_unstable();
    keys.dedup();
    keys.shrink_to_fit();
    keys
}

#[derive(Default)]
pub(super) struct Headers {
    owner: String,
    seq: u64,
    files: HashMap<PathBuf, Header>,
}

impl Headers {
    pub(super) fn owner_is(&self, uri: &str) -> bool {
        self.owner == uri
    }
    pub(super) fn invalidate(&mut self, path: &Path) -> bool {
        self.files.remove(path).is_some()
    }

    pub(super) fn collect(
        &mut self,
        ws: &UnityWorkspace,
        index: &ShaderIndex,
        doc: &DocState,
        name: &str,
    ) -> Lookup {
        if self.owner != doc.uri || self.seq != doc.context_seq {
            *self = Self {
                owner: doc.uri.clone(),
                seq: doc.context_seq,
                ..Self::default()
            };
        }
        let Edges {
            paths: mut roots,
            unresolved,
        } = includes(ws, &doc.path, &doc.projection.projected_text);
        if let Some(ctx) = doc.active_context() {
            roots.extend(ctx.preamble_includes.iter().cloned());
        }
        let env = doc.build_macro_env();
        let mut seen = HashSet::from([doc.path.clone()]);
        let mut budget = 16 * 1024 * 1024;
        let mut result = Lookup {
            uncertain: unresolved,
            ..Lookup::default()
        };
        let key = fingerprint(name);
        while let Some(path) = roots.pop() {
            if seen.len() > 512 {
                result.uncertain = true;
                break;
            }
            if !path.starts_with(&ws.root) {
                result.uncertain = true;
                continue;
            }
            if !seen.insert(path.clone()) {
                continue;
            }
            if let Some(file) = self.files.get(&path) {
                if file.size > budget {
                    self.files.remove(&path);
                    result.uncertain = true;
                    continue;
                }
                if file.names.binary_search(&key).is_err() {
                    budget -= file.size;
                    result.uncertain |= file.includes.unresolved;
                    roots.extend(file.includes.paths.iter().cloned());
                    continue;
                }
            }
            let Some(text) = index.read_source(&path, budget) else {
                result.uncertain = true;
                continue;
            };
            budget -= text.len();
            let projected = if text.contains('#') {
                Cow::Owned(project_source(&text, &env, false).projected_text)
            } else {
                Cow::Borrowed(text.as_str())
            };

            let file = self.files.entry(path.clone()).or_insert_with(|| Header {
                size: text.len(),
                includes: includes(ws, &path, &projected),
                names: names(&projected),
            });
            result.uncertain |= file.includes.unresolved;
            roots.extend(file.includes.paths.iter().cloned());
            if file.names.binary_search(&key).is_ok() {
                result.uncertain = true;
                result
                    .declarations
                    .extend(declarations(&clean(&projected), name));
            }
        }
        self.files.retain(|p, _| seen.contains(p));
        result
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn indexes_names_across_comments_and_deduplicates() {
        let keys = names("float Pick /* nearby */ (int x); // Phantom()\nfloat Pick(float y);");
        assert_eq!(
            keys.iter()
                .filter(|&&key| key == fingerprint("Pick"))
                .count(),
            1
        );
    }
}

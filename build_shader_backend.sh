#!/bin/bash
# Build from a clean snapshot without modifying the upstream checkout.
set -euo pipefail
cd "$(dirname "$0")"
revision=dc7c62297cf7df8fef6d521316fe6b7389ebc1f4
source_repo=${1:-.local/s0/own}
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
work=$(cd "$work" && pwd -P)
git -C "$source_repo" archive "$revision" src Directory.Build.props LICENSE | tar -x -C "$work"
git -C "$work" apply "$PWD/shader-lsp/shaderlab-ls.patch"
dotnet publish "$work/src/ShaderLab.LanguageServer" -c Release --no-self-contained -o "$work/out"
cp "$work/LICENSE" "$work/out/"
mkdir -p .tools/ownself
cp -R "$work/out/." .tools/ownself/

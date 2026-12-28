#!/bin/bash
# Experimental control only. Do not install over the deployed backend.
set -euo pipefail
cd "$(dirname "$0")/../.."
snapshot=$(mktemp -d "$PWD/.local/s2-frame.XXXXXX")
git -C .local/s0/own archive dc7c62297cf7df8fef6d521316fe6b7389ebc1f4 src Directory.Build.props LICENSE | tar -x -C "$snapshot"
git -C "$snapshot" apply "$PWD/shader-lsp/shaderlab-ls.patch"
python3 - "$snapshot/src/ShaderLab.LanguageServer/Protocol/MessageFraming.cs" <<'PY'
from pathlib import Path
import sys
p=Path(sys.argv[1])
text=p.read_text()
anchor='            await output.WriteAsync(header.AsMemory(), cancellationToken)'
assert text.count(anchor)==1
p.write_text(text.replace(anchor,'''            cancellationToken.ThrowIfCancellationRequested();
            cancellationToken = CancellationToken.None;
'''+anchor))
PY
dotnet publish "$snapshot/src/ShaderLab.LanguageServer" -c Release --no-self-contained -o "$PWD/.local/s2-backend"
cp "$snapshot/LICENSE" .local/s2-backend/

"""In-memory MMD4Unity replay with Winc snippet support and UTF-16 incremental edits."""
from pathlib import Path
import sys
import time
from verify_phase2 import LspClient


def replay(root: Path):
    with LspClient(root, "auto", snippets=True) as client:
        doc, lines, _ = client.open_file("Assets/MMD/Runtime/Rendering/RenderFeatures/MmdOutlineRendererFeature.cs")
        line = next(i for i, s in enumerate(lines) if "opaquePass.Setup(" in s)
        client.call("textDocument/hover", textDocument=doc, position=dict(line=line, character=14))
        version = 1
        col = 0

        def edit(start, end, text):
            nonlocal version, col
            version += 1
            span = dict(start=dict(line=line, character=start), end=dict(line=line, character=end))
            client.notify("textDocument/didChange", textDocument=dict(**doc, version=version),
                          contentChanges=[dict(range=span, text=text)])
            col = start + len(text)

        def complete(dot=False):
            ctx = dict(triggerKind=1)
            if dot:
                edit(col, col, ".")
                time.sleep(.120)  # Simulate Winc's debounce before requesting.
                ctx = dict(triggerKind=2, triggerCharacter=".")
            result, ms = client.call("textDocument/completion", textDocument=doc,
                                     position=dict(line=line, character=col), context=ctx)
            ordered = sorted(result["items"], key=lambda x: x["sortText"])
            print(f"v{version} RPC {ms} ms, first five:", [i["label"] for i in ordered[:5]])
            return {i["label"]: i for i in ordered}

        edit(0, 0, "            ren\n")
        col = 15
        assert next(iter(complete())) == "renderingData"
        edit(12, col, "renderingData")
        first = complete(True)
        assert next(iter(first)) == "cameraData"
        assert {"perObjectData", "log", "var"} <= first.keys()
        for ch in "per":
            edit(col, col, ch)
        edit(col - 3, col, "perObjectData")
        enum = complete(True)
        assert enum["HasFlag"]["insertText"] == "HasFlag($0)"
        assert enum["ToString"]["insertText"] == "ToString()$0"
        assert " & " in enum["hasLightData"]["textEdit"]["newText"]
        assert " == " in enum["isNone"]["textEdit"]["newText"]
        print("Enum:", enum["hasLightData"]["textEdit"])
        edit(12, col, "renderingData")
        second = complete(True)
        assert next(iter(second)) == "perObjectData"
        assert first.keys() == second.keys()
        edit(12, col, "renderingData.postProcessingEnabled")
        boolean = complete(True)
        assert {"if", "else", "logwarn", "logerror"} <= boolean.keys()
        print("Boolean:", boolean["if"]["textEdit"])
        print("PASS")


if __name__ == "__main__":
    replay(Path(sys.argv[1]))

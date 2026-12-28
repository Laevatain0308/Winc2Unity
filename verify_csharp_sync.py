"""Use existing project documents with only unsaved in-memory edits."""
import os
import signal
import time
from benchmark import read, send
from pathlib import Path
from verify_phase2 import LspClient, pos


def main():
    root = Path(os.getenv("UNITY_PROJECTS", Path.home() / "Documents/Unity/Project")) / "MMD4Unity"
    folder = "Assets/MMD/Runtime/Animation/"
    with LspClient(root, "auto") as c:
        target, _, original = c.open_file(folder + "MmdSampler.cs")
        caller, _, use = c.open_file(folder + "MmdAnimator.cs")
        use += "\nclass SyncCaller { float Read() => MMD.Runtime.Animation.MmdSampler.Ease(default, 1f); }\n"
        point = pos(use.splitlines(), "MmdSampler.Ease(default", 12)

        def edit(file, version, text):
            c.notify("textDocument/didChange", textDocument=dict(file, version=version), contentChanges=[dict(text=text)])

        def hover(file, at):
            value, ms = c.call("textDocument/hover", textDocument=file, position=at)
            md = (value or {}).get("contents", {}).get("value", "")
            print(ms, md[:180], flush=True)
            return md

        def wait_for_peer_error(expected):
            start = time.monotonic()
            signal.alarm(15)
            try:
                while True:
                    msg = read(c.proc.stdout)
                    params = msg.get("params", {})
                    if "method" in msg and "id" in msg:
                        result = [{} for _ in params.get("items", [])] if msg["method"] == "workspace/configuration" else None
                        send(c.proc.stdin, id=msg["id"], result=result)
                    if msg.get("method") == "textDocument/publishDiagnostics" and params.get("uri") == caller["uri"]:
                        if ("CS7036" in str(params["diagnostics"])) == expected:
                            print("peer push", expected, round(time.monotonic() - start, 3), flush=True)
                            break
            finally:
                signal.alarm(0)

        edit(caller, 2, use)
        assert "Ease" in hover(caller, point)
        for version in [2, 3, 4]:
            name = f"param{version}"
            summary = f"CurrentDocumentation{version}"
            text = original.replace("public static float Ease(Curve c, float t)",
                f"/// <summary>{summary}</summary>\n        public static float Ease(Curve c, float t, int {name} = 0)")
            edit(target, version, text)
            remote = hover(caller, point)
            local = hover(target, pos(text.splitlines(), "float Ease(", 7))
            for value in [remote, local]:
                assert name in value and summary in value, value
            signature, _ = c.call("textDocument/signatureHelp", textDocument=caller,
                                  position=pos(use.splitlines(), "default, 1f", 9))
            assert name in str(signature), signature
            locs, _ = c.call("textDocument/definition", textDocument=caller, position=point)
            assert locs[0]["uri"] == target["uri"] and locs[0]["range"]["start"]["line"] == pos(text.splitlines(), "float Ease(", 7)["line"]
        edit(target, 5, text.replace("int param4 = 0", "int requiredValue"))
        wait_for_peer_error(True)
        diag, _ = c.call("textDocument/diagnostic", textDocument=caller)
        assert "CS7036" in str(diag), diag
        c.notify("textDocument/didClose", textDocument=target)
        wait_for_peer_error(False)
        diag, _ = c.call("textDocument/diagnostic", textDocument=caller)
        assert "CS7036" not in str(diag), diag
        restored = hover(caller, point)
        assert "Ease" in restored and "param4" not in restored and "CurrentDocumentation" not in restored
        c.open_file(folder + "MmdSampler.cs")
        assert "param4" not in hover(caller, point)


if __name__ == "__main__":
    main()

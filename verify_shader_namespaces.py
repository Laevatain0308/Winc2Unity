"""Namespace collisions, conditional macros and navigation across open tabs."""
import tempfile
from pathlib import Path
from verify_shader_s1 import LspClient, pos_of, completion_labels


def test(root):
    folder = root / "Assets"
    folder.mkdir()
    (root / "Packages").mkdir()
    host = folder / "Root.shader"
    use = folder / "Body.hlsl"
    defs = folder / "Types.hlsl"
    body = """float Main() {
    Left::Data a;
    Right::Data b;
    return a.left + b.right + VALUE;
}
"""
    types = """struct Data { float global; };
namespace Left { struct Data { float left; }; }
namespace Right { struct Data { float right; }; }
#ifdef SECOND
#define VALUE 2
#else
#define VALUE 1
#endif
"""
    blocks = []
    for name, define in (("A", ""), ("B", "#define SECOND 1")):
        blocks.append(f'''Pass {{
Name "{name}"
HLSLPROGRAM
#pragma fragment Main
#pragma multi_compile _ VARIANT
{define}
#include "Prelude.hlsl"
#include "Body.hlsl"
ENDHLSL
}}''')
    host.write_text('Shader "Test" {\nSubShader {\n' + "\n".join(blocks) + '\n}\n}\n')
    (folder / "Prelude.hlsl").write_text('#include "Types.hlsl"\n')
    defs.write_text(types)
    use.write_text(body)
    c = LspClient(root)
    source, target = {"uri": use.as_uri()}, {"uri": defs.as_uri()}

    def cmd(method, doc, **params):
        return c.call("workspace/executeCommand", {
            "command": "winc.shader." + method,
            "arguments": [dict(doc, **params)],
        })

    def jump(needle, delta, line, name):
        got = c.call("textDocument/definition", {
            "textDocument": source, "position": pos_of(body, needle, delta),
        })
        assert len(got or []) == 1 and got[0]["uri"] == defs.as_uri(), (needle, got)
        want = {"line": line, "character": types.splitlines()[line].index(name)}
        assert got[0]["range"]["start"] == want, (needle, got, want)

    def caret(line):
        c.send(method="winc/contextLine", params={"textDocument": target, "version": 1, "line": line})
        return cmd("listContexts", target)["activeContextId"]

    try:
        c.call("initialize", {"rootUri": root.as_uri(), "capabilities": {
            "experimental": {"documentContext": True, "contextLine": True},
        }})
        c.send(method="initialized", params={})
        for doc, text in ((source, body), (target, types)):
            c.send(method="textDocument/didOpen", params={"textDocument": dict(
                doc, version=1, languageId="unity-hlsl", text=text)})
        cmd("setContext", source, contextId="Root.shader:B")
        cmd("setVariant", source, enable=["VARIANT"])
        jump("Left::Data", 7, 1, "Data")
        assert ":A:" in caret(0)
        assert ":B:" in caret(1)
        assert any(k["enabled"] and k["name"] == "VARIANT" for k in cmd("listContexts", target)["keywords"])
        cmd("setContext", target, contextId="Root.shader:A")
        jump("Right::Data", 8, 2, "Data")
        assert ":A:" in caret(2)
        jump("a.left", 3, 1, "left")
        jump("b.right", 3, 2, "right")
        jump("VALUE", 2, 4, "VALUE")
        cmd("setContext", source, contextId="Root.shader:A")
        jump("VALUE", 2, 6, "VALUE")
        for needle, expected in [("a.left", "left"), ("b.right", "right")]:
            fields = completion_labels(c.call("textDocument/completion", {
                "textDocument": source, "position": pos_of(body, needle, 2),
                "context": {"triggerKind": 2, "triggerCharacter": "."},
            }))
            assert fields == [expected], fields
        c.send(method="textDocument/didChange", params={"textDocument": dict(target, version=2),
               "contentChanges": [{"text": types + "float Broken() { float x = ; }\n"}]})
        jump("a.left", 3, 1, "left")
        print("PASS namespace isolation, macro binding, open tab navigation and partial edits")
    finally:
        c.close()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        test(Path(tmp).resolve())

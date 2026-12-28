"""Program-level checks for the deployed Rust + ownself pair, using only temporary assets."""

import tempfile
from pathlib import Path

from verify_shader_s1 import LspClient, completion_labels, pos_of


def test(root):
    assets = root / "Assets"
    assets.mkdir()
    (root / "Packages").mkdir()
    shader = assets / "Root.shader"
    header = assets / "Shared.hlsl"
    data = """#if defined(USE_A)
struct Data { float fromA; float baseField; };
#else
struct Data { float fromB; float baseField; };
#endif
float Read(Data input) { return input.baseField; }
"""
    header.write_text(data)
    src = 'Shader "Probe" {\nSubShader {\nHLSLINCLUDE\n#define SHARED 1\nENDHLSL\n'
    for name in "AB":
        (assets / (name + ".hlsl")).write_text(
            "float Vert(Data d) { return Read(d); }\n"
        )
        src += f'''Pass {{
Name "{name}"
HLSLPROGRAM
#pragma vertex Vert
#pragma multi_compile _ RED BLUE
#pragma shader_feature _ KW_{name}
#define USE_{name} 1
#include "Shared.hlsl"
#include "{name}.hlsl"
#if defined(USE_A)
float local{name};
#else
float isolated{name};
#endif
#if SHARED
float shared{name};
#endif
ENDHLSL
}}
'''
    src += "}\n}\n"
    shader.write_text(src)
    c = LspClient(root)
    sl = {"uri": shader.as_uri()}
    hd = {"uri": header.as_uri()}

    def cmd(doc, name="listContexts", **kw):
        return c.call(
            "workspace/executeCommand",
            {"command": "winc.shader." + name, "arguments": [dict(doc, **kw)]},
        )

    def change(doc, text, version):
        c.send(
            method="textDocument/didChange",
            params={
                "textDocument": dict(doc, version=version),
                "contentChanges": [{"text": text}],
            },
        )

    def select(name):
        return cmd(hd, "setContext", contextId="Root.shader:" + name)

    def caret(line, version):
        c.send(
            method="winc/contextLine",
            params={"textDocument": sl, "line": line, "version": version},
        )
        return cmd(sl)

    def lookup(doc, pos):
        return c.call("textDocument/definition", {"textDocument": doc, "position": pos})

    def fields(text, needle="input.baseField"):
        return completion_labels(
            c.call(
                "textDocument/completion",
                {
                    "textDocument": hd,
                    "position": pos_of(text, needle, len("input.")),
                    "context": {"triggerKind": 2, "triggerCharacter": "."},
                },
            )
        )

    try:
        c.call(
            "initialize",
            {
                "rootUri": root.as_uri(),
                "capabilities": {
                    "experimental": {"documentContext": True, "contextLine": True}
                },
            },
        )
        c.send(method="initialized", params={})
        for doc, lang, text in [(sl, "shaderlab", src), (hd, "unity-hlsl", data)]:
            c.send(
                method="textDocument/didOpen",
                params={
                    "textDocument": dict(doc, languageId=lang, version=1, text=text)
                },
            )
        result = cmd(sl)
        assert (
            len(c.doc_contexts[sl["uri"]]) == 1 and len(c.doc_contexts[hd["uri"]]) == 2
        )
        off = {r["start"]["line"] for r in result["inactiveRegions"]}
        assert off == {
            pos_of(src, "isolatedA")["line"],
            pos_of(src, "localB")["line"],
        }, off
        line = pos_of(src, "KW_B")["line"]
        assert ":A:" in caret(line, 0)["activeContextId"]
        seq = caret(line, 1)
        assert ":B:" in seq["activeContextId"]
        assert caret(line + 1, 1)["contextSeq"] == seq["contextSeq"]
        assert "KW_B" in str(c.doc_contexts[sl["uri"]]) and "KW_A" not in str(
            c.doc_contexts[sl["uri"]]
        )
        for name in "ABA":
            select(name)
            assert fields(data) == ["baseField", "from" + name], name
            got = lookup(hd, pos_of(data, "input.baseField", 6))
            assert (
                len(got) == 1
                and got[0]["uri"] == hd["uri"]
                and got[0]["range"]["start"]["line"] == (1 if name == "A" else 3)
            ), got
        before = select("B")["activeContextId"]
        change(sl, "\n" + src, 2)
        assert cmd(hd)["activeContextId"] == before
        assert fields(data) == ["baseField", "fromB"]
        for name in "AB":
            line = pos_of("\n" + src, 'Name "' + name + '"')["line"] + 2
            target = lookup(sl, {"line": line, "character": 16})
            assert (
                len(target) == 1
                and target[0]["uri"] == (assets / (name + ".hlsl")).as_uri()
            ), target
        both = cmd(hd, "setVariant", enable=["BLUE", "RED"])
        assert both["keywords"]["RED"] and not both["keywords"]["BLUE"]
        assert cmd(hd, "toggleVariant", keyword="RED")["keywords"]["BLUE"]
        # Change only the live caller. Cached header queries must now see its new environment.
        change(sl, src.replace("#define USE_B", "#define USE_A"), 3)
        assert fields(data) == ["baseField", "fromA"]
        change(sl, src, 4)
        assert fields(data) == ["baseField", "fromB"]
        live = data.replace("input.baseField", "input.")
        change(hd, live, 2)
        assert fields(live, "input.") == ["baseField", "fromB"]
        change(hd, data.replace("fromB", "renamed"), 3)
        assert fields(data.replace("fromB", "renamed")) == ["baseField", "renamed"]
        c.send(method="textDocument/didClose", params={"textDocument": sl})
        assert fields(data.replace("fromB", "renamed")) == ["baseField", "renamed"]
    finally:
        c.close()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        test(Path(tmp).resolve())
    print("S3 program, caret, variant, F12, recovery and live dependency checks passed")

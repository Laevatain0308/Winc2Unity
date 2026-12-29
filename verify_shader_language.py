"""HLSL editor tests. Source is confined to a temporary Unity-shaped workspace."""
from pathlib import Path
from tempfile import TemporaryDirectory
from verify_shader_development import Editor
from verify_shader_s1 import LspClient, pos_of

HOST = """Shader "Test" {
SubShader {
Pass {
Name "Main"
HLSLPROGRAM
#pragma vertex Vertex
#pragma fragment Fragment
#pragma multi_compile_fragment _ DETAIL
#include "Defs.hlsl"
#include "Use.hlsl"
ENDHLSL
}
}
}
"""
DEFS = """struct Payload { float3 color; };
typedef Payload Packet;
typedef float3 RGB;
typedef RGB Tint;
typedef vector<float, 3> ColorVec;
typedef matrix<float, 3, 3> Basis;
typedef Tint Shade;
template<typename T> T identity(T value) { return value; }
template<class T, typename U> U second(T x, U y) { return y; }
float choose(float a) {return a;}
float choose(float3 a) {return a.x;}
float choose(int a) {return a;}
float prefer(float3 x) { return x.x; }
float prefer(int x) { return x; }
float widen(double x) {return x;}
float widen(int x) {return x;}
float amb(float3 a, int b) {return b;}
float amb(int a, float3 b) {return a;}
#ifdef SHADER_STAGE_FRAGMENT
#ifdef DETAIL
float selected(float a) {return 3;}
#else
float selected(float a) {return 2;}
#endif
#else
float selected(float a) {return 1;}
#endif
float outside(float x) {return selected(x * 2);}
float both(float x) {return selected(x * 3);}
"""
USE = """float sharedFn(float x) {return selected(x);}
float leaf(float x) {return selected(x + 1);}
float indirect(float x) {return leaf(x);}
float Vertex(float v) {return sharedFn(v) + both(v);}
float Fragment(float f) {
    Tint tint; Packet p; ColorVec vec; Basis basis; vector<float,3> direct;
    float r = choose(tint) + choose(p.color);
    r += choose(identity(tint)) + choose(identity<float3>(tint));
    r += choose(second(1, tint)) + choose(second<int,float3>(1, tint));
    r += choose(vec) + choose(basis[0]) + choose(direct);
    r += prefer(1.0) + widen(f) + amb(f, f);
    return sharedFn(f) + indirect(f) + outside(f) + both(f) + r;
}
"""


def run(root):
    folder = root / "Assets"
    folder.mkdir()
    (root / "Packages").mkdir()
    (folder / "Main.shader").write_text(HOST)
    (folder / "Defs.hlsl").write_text(DEFS)
    path = folder / "Use.hlsl"
    path.write_text(USE)
    e = Editor(root, path)
    try:
        e.edit(USE)

        def check(marker, *targets):
            got = e.s.definition(path, e.pos(marker))
            lines = [DEFS[:DEFS.index(target)].count("\n") for target in targets]
            assert sorted((h[0], h[1]) for h in got) == sorted(("Defs.hlsl", n) for n in lines), (marker, got, lines)

        check("Ti|nt tint", "typedef RGB Tint")
        assert "Tint" in e.completion("Ti|nt tint")
        e.check("id|entity(tint)", "Defs.hlsl", "identity(T value)")
        check("Pac|ket p", "typedef Payload Packet")
        check("p.|color", "struct Payload")
        assert e.completion("p.|color") == {"color"}
        for arg in ("vec", "basis[0]", "direct", "tint", "p.color", "identity(tint)", "identity<float3>(tint)",
                    "second(1, tint)", "second<int,float3>(1, tint)"):
            check("cho|ose(" + arg + ")", "float choose(float3")
        check("iden|tity<float3>", "template<typename T>")
        check("pre|fer(1.0)", "float prefer(float3")
        check("wid|en(f)", "float widen(double")
        check("am|b(f, f)", "float amb(float3", "float amb(int")
        for detail in (False, True, False):
            e.s.set(path, ["DETAIL"] if detail else [], [])
            frag = "float selected(float a) {return " + ("3" if detail else "2")
            check("sel|ected(x + 1)", frag)
            check("sel|ected(x);", frag, "float selected(float a) {return 1")
        e.edit(USE.replace("    float r =", "    float broken = ;\n    float r ="))
        check("p.|color", "struct Payload")
        check("cho|ose(tint)", "float choose(float3")
        for line in ("    p.", "    p.co", "    choose(p.", "    choose(identity(p."):
            e.edit(USE.replace("    return sharedFn", line + "\n    return sharedFn"))
            assert e.completion(line + "|\n") == {"color"}, line
        e.edit(USE)
        check("p.|color", "struct Payload")
        e.s.definition(path, e.pos("ti|nt;"))
        # Direct open, without following a definition hint.
        path = folder / "Defs.hlsl"
        e.path, e.uri = path, path.as_uri()
        e.edit(DEFS)
        for detail in (True, False):
            e.s.set(path, ["DETAIL"] if detail else [], [])
            frag = "float selected(float a) {return " + ("3" if detail else "2")
            check("sel|ected(x * 2)", frag)
            check("sel|ected(x * 3)", frag, "float selected(float a) {return 1")
    finally:
        e.s.close()


def follow_calls(root):
    path = root / "Assets/Use.hlsl"
    doc = {"uri": path.as_uri()}
    c = LspClient(root)

    def jump(marker):
        return c.call("textDocument/definition", {
            "textDocument": doc, "position": pos_of(USE, marker, 1)})

    try:
        c.call("initialize", {"rootUri": root.as_uri(), "capabilities": {
            "experimental": {"documentContext": True, "contextLine": True}}})
        c.send(method="initialized", params={})
        c.send(method="textDocument/didOpen", params={"textDocument": dict(
            doc, languageId="unity-hlsl", text=USE, version=1)})
        for marker, result in (("sharedFn(v)", 1), ("sharedFn(f)", 2), ("sharedFn(v)", 1)):
            hits = jump(marker)
            assert len(hits) == 1 and hits[0]["uri"] == path.as_uri(), hits
            c.send(method="winc/contextLine", params={"textDocument": doc, "version": 1,
                   "line": hits[0]["range"]["start"]["line"]})
            targets = jump("selected(x);")
            line = DEFS[:DEFS.index(f"float selected(float a) {{return {result};")].count("\n")
            assert [t["range"]["start"]["line"] for t in targets] == [line], (marker, targets)
    finally:
        c.close()


if __name__ == "__main__":
    with TemporaryDirectory() as tmp:
        run(Path(tmp).resolve())
        follow_calls(Path(tmp).resolve())
    print("PASS aliases, templates, conversions, multiple callers and edit recovery")

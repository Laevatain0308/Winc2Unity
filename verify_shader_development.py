"""Exercise the public LSP with unsaved EndField overlays and a small overload oracle."""
import tempfile
from pathlib import Path
from experiments.s2 import run as bench


class Editor:
    def __init__(self, root, path):
        self.s = bench.Session("s1", root)
        self.path = path
        self.uri = path.as_uri()

    def edit(self, text):
        self.text = text
        self.s.open(self.path, text)

    def pos(self, marker):
        left, right = marker.split("|")
        return bench.position(self.text, self.text.index(left + right) + len(left))

    def completion(self, marker):
        prefix = marker.split("|")[0]
        ctx = {"triggerKind": 1}
        if prefix.endswith((":", ".")):
            ctx = {"triggerKind": 2, "triggerCharacter": prefix[-1]}
        return set(bench.s1.completion_labels(self.s.c.call("textDocument/completion", {
            "textDocument": {"uri": self.uri}, "position": self.pos(marker), "context": ctx})))

    def check(self, marker, filename, signature, line=None):
        pos = self.pos(marker)
        got = self.s.definition(self.path, pos)
        assert len(got) == 1 and got[0][0] == filename, (marker, got, filename)
        if line is not None:
            assert got[0][1] == line, (marker, got, line)
        hover = self.s.c.call("textDocument/hover", {
            "textDocument": {"uri": self.uri}, "position": pos})
        assert hover and signature in hover["contents"]["value"], (marker, signature, hover)


def hair():
    root = bench.s1.PROJECTS / "MMD4Unity"
    path = root / "Assets/MMDLocal/EndField/Shaders/Character/Hair/HairLitForwardPass.hlsl"
    e = Editor(root, path)
    source = path.read_text()
    try:
        e.edit(source)
        for name, flags in [("ForwardLit", []), ("HairBangsReveal", ["_SHADOWS_SOFT"]),
                            ("ForwardLit", ["_SCREEN_SPACE_OCCLUSION"]), ("ForwardLit", [])]:
            e.s.command("setContext", uri=e.uri, contextId="Endfield_Hair.shader:" + name)
            e.s.set(path, flags, [])
            e.check("Univ|ersalFragmentPBR", "EndfieldLightingFunctions.hlsl",
                    "UniversalFragmentPBR(Endfield::InputData")
            e.check("Init|ializeSurfaceData", "HairLitInput.hlsl", "InitializeSurfaceData(")
            assert "UniversalFragmentPBR" in e.completion("Univ|ersalFragmentPBR")
            assert e.completion("Endfield::|InputData") == {"InputData", "SurfaceData"}
            assert e.completion("inputData.po|sitionWS") == {"positionWS", "positionCS"}
            print("Hair", name, flags)
        for partial, marker, expected in [
                ("inputData.", "inputData.|\n", "positionWS"),
                ("inputData.po", "inputData.po|\n", "positionWS"),
                ("Endfield::", "Endfield::|\n", "SurfaceData"),
                ("Endfield::Sur", "Endfield::Sur|\n", "SurfaceData")]:
            e.edit(source.replace("    return Universal", "    " + partial + "\n    return Universal"))
            values = e.completion(marker)
            assert expected in values, (partial, values)
            e.edit(source)
            e.check("Univ|ersalFragmentPBR", "EndfieldLightingFunctions.hlsl", "UniversalFragmentPBR(")
    finally:
        e.s.close()


def overloads(root):
    a = root / "Assets"
    a.mkdir()
    (root / "Packages").mkdir()
    (a / "Root.shader").write_text("""Shader "Test" {
 SubShader {
 Pass {
 Name "Main"
 HLSLPROGRAM
 #pragma vertex Vert
 #pragma fragment Frag
 #pragma multi_compile_fragment _ TEST
 #include "Nested.hlsl"
 ENDHLSL
 }
 }
 }
""")
    (a / "Nested.hlsl").write_text('#include "Types.hlsl"\n#include "Use.hlsl"\n')
    types = """namespace L { struct Data { float left; }; float eval(Data p) { return p.left; } }
namespace R { struct Data { float right; }; float eval(Data p) { return p.right; } }
#ifdef SHADER_STAGE_FRAGMENT
#ifdef TEST
struct V {float fieldTest;};
#else
struct V {float fieldFrag;};
#endif
#else
struct V {float fieldVert;};
#endif
#if defined(SHADER_STAGE_FRAGMENT)
float selected(float x) {return x;}
#else
float selected(float x) {return 0;}
#endif
float helper(float x) {return selected(x);}
struct Inner { float3 normal; };
struct Outer { Inner item; };
Inner makeInner() { Inner result; return result; }
float pair(float a, float2 b) {return 0;}
float pair(float2 a, float b) {return 0;}
float mutate(inout float2 a) {return 0;}
float mutate(inout float3 a) {return 0;}
float arr(float a[2]) {return 0;}
float arr(float a[3]) {return 0;}
float tex(Texture2D<float4> t) {return 0;}
float tex(Texture2D<float> t) {return 0;}
float opt(float a, float b = 1.0) {return 0;}
float opt(float2 a, float b = 1.0) {return 0;}
float2 build(float x) {return x.xx;}
float3 build(float3 x) {return x;}
"""
    cases = {"L::Data": ["a"], "R::Data": ["b"], "float3": ["c", "c.rgb", "(float3)c", "o.item.normal", "makeInner().normal", "m[0]", "true ? c : c"],
             "float2": ["c.xy", "float2(1,2)", "build(1.0)", "c.xy + c.xy"],
             "float": ["1.0", "c.x", "c[1]", "-1.0"], "uint": ["1u"],
             "int": ["1"], "float3x3": ["m"], "bool": ["true"]}
    for ty in cases:
        types += f"float pick({ty} x) {{return 1;}}\n"
    (a / "Types.hlsl").write_text(types)
    body = """float Vert(V v) {
#if defined(SHADER_STAGE_VERTEX) && !defined(TEST)
    return v.fieldVert;
#endif
}
float Frag(V v) {
    L::Data a; R::Data b; float3 c; float3x3 m;
    Outer o; float list[3]; Texture2D<float> textureValue;
    float y = helper(1.0) + L::eval(a) + R::eval(b);
    y += pair(c.xy, 0.0) + mutate(c) + arr(list) + tex(textureValue) + opt(c.xy);
#if defined(SHADER_STAGE_FRAGMENT)
#ifdef TEST
    y += v.fieldTest;
#else
    y += v.fieldFrag;
#endif
#endif
    return y + """ + " + ".join(f"pick({arg})" for args in cases.values() for arg in args) + """;
}
"""
    path = a / "Use.hlsl"
    path.write_text(body)
    e = Editor(root, path)
    try:
        e.edit(body)
        for enabled in (False, True, False):
            e.s.set(path, ["TEST"] if enabled else [], [])
            for field in ("fieldVert", "fieldTest" if enabled else "fieldFrag"):
                marker = "v.|" + field
                e.check(marker, "Types.hlsl", "float " + field)
                assert e.completion(marker) == {field}, (marker, e.completion(marker))
            inactive = "v.|fieldFrag" if enabled else "v.|fieldTest"
            assert not e.completion(inactive)
        for name in ("L", "R"):
            e.check(name + "::ev|al", "Types.hlsl", name + "::eval(" + name + "::Data")
            assert e.completion(name + "::|eval") == {"Data", "eval"}
            result = e.s.c.call("textDocument/signatureHelp", {
                "textDocument": {"uri": e.uri}, "position": e.pos(name + "::eval(|"),
                "context": {"triggerKind": 2, "triggerCharacter": "(", "isRetrigger": False}})
            assert [sig["label"] for sig in result["signatures"]] == [
                f"float {name}::eval({name}::Data p)"], result
        for prefix in ("o.item.", "makeInner()."):
            e.check(prefix + "|normal", "Types.hlsl", "float3 normal")
            assert e.completion(prefix + "|normal") == {"normal"}
        for marker, target in [
                ("pa|ir(c.xy", "float pair(float2 a, float b)"),
                ("mu|tate(c)", "float mutate(inout float3 a)"),
                ("ar|r(list)", "float arr(float a[3])"),
                ("te|x(textureValue)", "float tex(Texture2D<float> t)"),
                ("op|t(c.xy)", "float opt(float2 a, float b = 1.0)")]:
            e.check(marker, "Types.hlsl", target, types[:types.index(target)].count("\n"))
        for ty, args in cases.items():
            target = f"float pick({ty} x)"
            line = types[:types.index(target)].count("\n")
            for arg in args:
                e.check("pi|ck(" + arg + ")", "Types.hlsl", target, line)
        # An unfinished argument must not turn into a confident wrong jump.
        e.edit(body.replace("pick(a)", "pick(incompleteName)"))
        hits = e.s.definition(e.path, e.pos("pi|ck(incompleteName)"))
        assert len(hits) == len(cases), hits
        for partial, want in [("o.item.", {"normal"}), ("o.item.no", {"normal"}),
                              ("L::", {"Data", "eval"}), ("makeInner().", {"normal"})]:
            e.edit(body.replace("    return y +", "    " + partial + "\n    return y +"))
            assert e.completion(partial + "|\n") == want, partial
        e.edit(body)
        e.check("hel|per(1.0)", "Types.hlsl", "float helper(")
        e.path = a / "Types.hlsl"
        e.uri = e.path.as_uri()
        e.edit(types)
        e.check("sel|ected(x)", "Types.hlsl", "float selected(",
                types[:types.index("float selected")].count("\n"))
    finally:
        e.s.close()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        overloads(Path(tmp).resolve())
    hair()
    print("PASS stage, overload, Hair pass, variant and incomplete edit checks")

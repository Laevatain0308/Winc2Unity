"""Real nested ShaderLab definitions with unsaved overlays only."""
import re
from experiments.s2 import run as bench


def main():
    root = bench.s1.PROJECTS / "MMD4Unity"
    folder = root / "Assets/MMDLocal/EndField/Shaders"
    skin = folder / "Character/Skin"
    forward = skin / "SkinLitForwardPass.hlsl"
    inputs = skin / "SkinLitInput.hlsl"
    library = folder / "ShaderLibrary/Lighting"
    common = library / "EndfieldLightingCommon.hlsl"
    functions = library / "EndfieldLightingFunctions.hlsl"
    s = bench.Session("s1", root)
    buffers = {}
    checks = 0

    def open_file(path, text=None):
        buffers[path] = path.read_text() if text is None else text
        s.open(path, buffers[path])

    def close(path):
        s.c.send(method="textDocument/didClose", params={"textDocument": {"uri": path.as_uri()}})
        buffers.pop(path)
        s.versions.pop(path.as_uri())

    def info(path):
        return s.command("listContexts", uri=path.as_uri())

    def expect(path, use, dest, decl, last=False):
        nonlocal checks
        text = buffers[path]
        target = buffers[dest] if dest in buffers else dest.read_text()
        pos = bench.position(text, (text.rindex(use) if last else text.index(use)) + 1)
        got = s.definition(path, pos)
        at = target.rindex(decl) if last else target.index(decl)
        symbol = re.match(r"\w+", use).group()
        want = [bench.target(dest, target, at + decl.index(symbol))]
        assert got == want, (path.name, use, got, want)
        checks += 1

    try:
        open_file(forward)
        contexts = info(forward)["contexts"]
        for face in (True, False, True):
            label = "Endfield_Face.shader:ForwardLit" if face else "Endfield_BodySkin.shader:ForwardLit"
            ctx = next(c for c in contexts if c["label"] == label)
            s.command("setContext", uri=forward.as_uri(), contextId=ctx["id"])
            flags = ["_MAIN_LIGHT_SHADOWS"] if face else []
            s.set(forward, flags, [])
            expect(forward, "_BaseMap", inputs, "TEXTURE2D(_BaseMap)", last=not face)
            for name, file in (("UNITY_SETUP_INSTANCE_ID", "UnityInstancing.hlsl"),
                               ("TransformObjectToHClip", "SpaceTransforms.hlsl"),
                               ("GetNormalizedScreenSpaceUV", "ShaderVariablesFunctions.hlsl")):
                got = s.definition(forward, bench.position(buffers[forward], buffers[forward].index(name) + 1))
                assert len(got) == 1 and got[0][0] == file, (name, got)
            expect(forward, "Endfield::SurfaceData", common, "namespace Endfield")
            expect(forward, "InputData inputData;", common, "struct InputData")
            expect(forward, "SurfaceData surfaceData", common, "struct SurfaceData")
            expect(forward, "CustomPBRParams custom", common, "struct CustomPBRParams")
            expect(forward, "positionWS = input", common, "float3 positionWS;")
            expect(forward, "normalizedScreenSpaceUV =", common, "float2 normalizedScreenSpaceUV;")
            pos = bench.position(buffers[forward], buffers[forward].index("inputData.positionWS")+10)
            fields = set(s.completion(forward, pos))
            assert {"linearDepth", "positionCS", "normalizedScreenSpaceUV"} <= fields and "uv" not in fields, fields
            expect(forward, "InitializeSurfaceData(input", inputs, "void InitializeSurfaceData(", last=not face)
            open_file(inputs)
            state = info(inputs)
            assert state["activeContextId"] == ctx["id"], state["activeContextId"]
            assert {k["name"] for k in state["keywords"] if k["enabled"]} == set(flags)
            expect(inputs, "GetDefaultSurfaceData(", common, "SurfaceData GetDefaultSurfaceData(", last=not face)
            open_file(common)
            assert info(common)["activeContextId"] == ctx["id"]
            open_file(common, "// 中🙂\n" + common.read_text())
            expect(forward, "InputData inputData;", common, "struct InputData")
            close(common)
            expect(forward, "InputData inputData;", common, "struct InputData")
            close(inputs)
            expect(forward, "UniversalFragmentPBR(", functions, "float4 UniversalFragmentPBR(")
            open_file(functions)
            assert info(functions)["activeContextId"] == ctx["id"]
            model = "LightingPhysicallyFace" if face else "LightingPhysicallySkin"
            expect(functions, model + "(", common, "float3 " + model + "(")
            close(functions)
        print("PASS", checks, "exact nested targets, Face / BodySkin / Face, completion, variant and overlay restore")
    finally:
        s.close()


if __name__ == "__main__":
    main()

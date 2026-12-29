"""Overload-sensitive callers, resource access and type/value template binding."""
from pathlib import Path
from tempfile import TemporaryDirectory
from verify_shader_development import Editor
from verify_shader_language import HOST
from experiments.s2 import run as bench

TYPES = """struct Row { float3 color; };
#ifdef SHADER_STAGE_VERTEX
float stageValue(float x) {return 1;}
#else
float stageValue(float x) {return 2;}
#endif
float pick(float x) {return 0;}
float pick(float2 x) {return 0;}
float pick(float3 x) {return 0;}
float pick(float4 x) {return 0;}
float pick(uint x) {return 0;}
"""
HELPERS = """float viaScalar(float x) {return stageValue(x);}
float viaVector(float2 v) {return stageValue(v.x);}
float route(float x) {return viaScalar(x);}
float route(float2 v) {return viaVector(v);}
"""
BODY = """float Vertex(float x) {return route(x);}
float Fragment(float2 v) {return route(v);}
"""
GENERIC = """template<typename T, int N> vector<T,N> replicate(T x) {return (vector<T,N>)x;}
template<typename T, uint N> T first(vector<T,N> x) {return x.x;}
template<typename T> T fetch(StructuredBuffer<T> b, int i) {return b[i];}
template<typename T> T spec(T x) {return x;}
template<> float3 spec<float3>(float3 x) {return x;}
template<int Bias, bool Enabled> float2 offsetPair(float2 v) {return v;}
template<typename T, int R, int C> vector<T,C> testRow(matrix<T,R,C> value) {return value[0];}
Texture2DMS<float2,4> msaa;
RWTexture2D<float3> rwTex;
Texture2DArray<float2> atlas;
StructuredBuffer<Row> rows;
Texture2D<float4> tex;
RWStructuredBuffer<float2> pairs;
SamplerState samp;
ByteAddressBuffer bytes;
"""
ARGS = [("replicate<float,3>(x)", "float3"), ("first(v)", "float"),
        ("first<float,2>(v)", "float"), ("rows[0].color", "float3"),
        ("fetch(rows,0).color", "float3"), ("pairs[0]", "float2"),
        ("tex.SampleLevel(samp,v,0)", "float4"), ("tex.Load(int3(0,0,0))", "float4"),
        ("tex.Sample(samp,v).xyz", "float3"), ("bytes.Load(0)", "uint"),
        ("offsetPair<-1,true>(v)", "float2"), ("testRow(mat)", "float3"), ("msaa.Load(int2(0,0),0)", "float2"),
        ("rwTex[int2(0,0)]", "float3"), ("atlas.Sample(samp,c)", "float2"),
        ("spec(c)", "float3"), ("spec<float3>(c)", "float3")]


def fixture(root, defs, body):
    folder = root / "Assets"
    folder.mkdir(exist_ok=True)
    (root / "Packages").mkdir(exist_ok=True)
    (folder / "Main.shader").write_text(HOST)
    (folder / "Defs.hlsl").write_text(defs)
    (folder / "Use.hlsl").write_text(body)
    return folder


def exercise(root, external):
    defs, body = (TYPES + HELPERS, BODY) if external else (TYPES, HELPERS + BODY)
    folder = fixture(root, defs, body)
    path = folder / ("Defs.hlsl" if external else "Use.hlsl")
    e = Editor(root, path)
    try:
        e.edit(path.read_text())
        for flip in (False, True, False):
            changed = BODY.replace("route(x)", "route(float2(x,x))").replace("route(v)", "route(v.x)") if flip else BODY
            if external:
                e.s.open(folder / "Use.hlsl", changed)
            else:
                e.edit(HELPERS + changed)
            for marker, vert in (("sta|geValue(x)", not flip), ("sta|geValue(v.x)", flip)):
                e.check(marker, "Defs.hlsl", "stageValue(", 2 if vert else 4)
    finally:
        e.s.close()


def resources(root):
    body = """float Vertex(float x) {return x;}
float Fragment(float2 v) {
    float x; float3 c; float2x3 mat;
    return """ + " + ".join("pick(" + a + ")" for a, _ in ARGS) + ";\n}\n"
    folder = fixture(root, TYPES + GENERIC, body)
    e = Editor(root, folder / "Use.hlsl")
    try:
        e.edit(body)
        for arg, ty in ARGS:
            e.check("pi|ck(" + arg + ")", "Defs.hlsl", f"pick({ty} x)")
        e.check("spe|c<float3>", "Defs.hlsl", "spec", len(TYPES.splitlines()) + 4)
        e.check("spe|c(c)", "Defs.hlsl", "spec", len(TYPES.splitlines()) + 4)
        e.edit(body.replace("float x;", "float padding; float x;"))
        e.check("pi|ck(replicate<float,3>(x))", "Defs.hlsl", "pick(float3 x)")
        e.check("spe|c<float3>", "Defs.hlsl", "spec", len(TYPES.splitlines()) + 4)
        for owner in ("rows[0]", "fetch(rows,0)"):
            e.check(owner + ".|color", "Defs.hlsl", "float3 color", 0)
            assert e.completion(owner + ".|color") == {"color"}
    finally:
        e.s.close()


def endfield():
    root = bench.s1.PROJECTS / "MMD4Unity"
    path = root / "Assets/MMDLocal/EndField/Shaders/Character/Skin/SkinLitForwardPass.hlsl"
    original = path.read_text()
    stage = TYPES[TYPES.index("#ifdef"):TYPES.index("float pick")]
    source = original.replace("Varyings LitPassVertex", stage + HELPERS + "Varyings LitPassVertex")
    e = Editor(root, path)
    try:
        e.edit(source)
        e.s.command("setContext", uri=e.uri, contextId="Endfield_BodySkin.shader:ForwardLit")
        for flip in (False, True, False):
            v = "input.positionOS.xy" if flip else "input.positionOS.x"
            f = "input.uv.x" if flip else "input.uv"
            vertex = source.replace("Varyings output;", f"float probeV = route({v});\n    Varyings output;")
            e.edit(vertex)
            e.check(f"rou|te({v})", path.name, "route(float2 " if flip else "route(float ")
            both = vertex.replace("InitializeSurfaceData(input.uv,", f"float probeF = route({f});\n    InitializeSurfaceData(input.uv,")
            e.edit(both)
            e.check(f"rou|te({f})", path.name, "route(float " if flip else "route(float2 ")
            for marker, vert in (("sta|geValue(x)", not flip), ("sta|geValue(v.x)", flip)):
                line = next(i for i, row in enumerate(both.splitlines())
                            if "float stageValue" in row and ("return 1" if vert else "return 2") in row)
                e.check(marker, path.name, "stageValue(", line)
        e.edit(original)
        e.check("InitializeSur|faceData(input.uv", "SkinLitInput.hlsl", "InitializeSurfaceData(")
    finally:
        e.s.close()


if __name__ == "__main__":
    with TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        for external in (False, True):
            exercise(root, external)
        resources(root)
    endfield()
    print("PASS concrete overload paths, body edits, templates, resources")

"""Probe a completion-only placeholder without changing the original file or offset."""

import json

from run import A, P, Session, position, s1, utf16


def test(name):
    mmd = name == "MMD"
    root = s1.PROJECTS / ("MMD4Unity" if mmd else "LaevatainRenderPipeline")
    if mmd:
        base = root / "Assets/MMD/Runtime/Rendering/Shaders"
        shader, header = base / "MmdClassic.shader", base / "MmdCommon.hlsl"
        entry, receiver, fixed = "MmdDepthVertex", "input", "positionOS"
    else:
        base = root / "Assets/Scripts/Rendering/Shader"
        shader, header = base / "Lit/Lit.shader", base / "Common/DepthOnlyPass.hlsl"
        entry, receiver, fixed = "DepthOnlyVertex", "output", "positionCS"
    src, txt = shader.read_text(), header.read_text()
    program = utf16(src[: src.index("#pragma vertex " + entry)])
    pos = txt.index("    return output;", txt.index(entry + "("))
    rows = []
    for e in ("s1", "guard"):
        s = Session(e, root)
        try:
            s.open(shader, src)
            s.open(header, txt)
            if e == "s1":
                s.command(
                    "setContext",
                    uri=header.as_uri(),
                    contextId=shader.name + ":DepthOnly",
                )
            for flags in ([A], [], [A]):
                for token in ["", "__s2_cursor"] if s.direct else [""]:
                    head = txt[:pos] + "    float2 temp = " + receiver + "."
                    text = head + token + ";\n" + txt[pos:]
                    s.open(header, text)
                    keys = [A] if mmd else [A, P]
                    if s.direct:
                        r = s.raw(
                            uri=header.as_uri(),
                            complete=utf16(head),
                            **s.build(program, flags, keys),
                        )
                        result = r["result"]
                        fields = result.get("fields")
                    else:
                        s.set(header, flags, keys)
                        fields = s.completion(header, position(text, len(head)))
                        result = {}
                    expected = sorted([fixed] + (["uv"] if flags else []))
                    rows.append(
                        {
                            "engine": e,
                            "flags": flags,
                            "token": token,
                            "fields": fields,
                            "expected": expected,
                            "ok": sorted(fields or []) == expected,
                            "status": result.get("completion"),
                        }
                    )
        finally:
            s.close()
    return rows


print(json.dumps({n: test(n) for n in ["MMD", "LRP"]}, indent=2))

"""Same open header, two different callers. Test both complete and incomplete code."""

import json
import tempfile
from pathlib import Path

from run import Session, hits, position, target


def probe(e, root, shader, src, header, text):
    s = Session(e, root)
    try:
        s.open(shader, src)
        s.open(header, text)
        uri = header.as_uri()
        result = []
        if not s.direct:
            contexts = s.command("listContexts", uri=uri)["contexts"]
        for n in "ABA":
            if s.direct:
                opts = s.build(
                    src.index("#pragma vertex", src.index('Name "' + n + '"')), [], []
                )
            else:
                ctx = next(x for x in contexts if x["passName"] == n)
                s.command("setContext", uri=uri, contextId=ctx["id"])
            at = text.index("input.baseField") + 6
            if s.direct:
                r = s.raw(uri=uri, offset=at, complete=at, **opts)["result"]
                got = hits(r.get("hits"))
                fields = r.get("fields")
            else:
                got = s.definition(header, position(text, at))
                fields = s.completion(header, position(text, at))
            wanted = "from" + n
            expected = [
                target(header, text, text.index("baseField", text.index(wanted)))
            ]
            result.append(
                {
                    "caller": n,
                    "got": got,
                    "expected": expected,
                    "fields": fields,
                    "ok": got == expected
                    and sorted(fields or []) == sorted([wanted, "baseField"]),
                }
            )
        # Unsaved header. Leave exactly one dot followed by a semicolon.
        for prefix in ("", "f"):
            live = text.replace("input.baseField;", "input." + prefix + ";")
            s.open(header, live)
            pos = at + len(prefix)
            if s.direct:
                r = s.raw(uri=uri, complete=pos, prefix=prefix, **opts)["result"]
                fields = r.get("fields")
            else:
                fields = s.completion(header, position(live, pos))
            result.append(
                {
                    "prefix": prefix,
                    "fields": fields,
                    "ok": "fromA" in (fields or []) and "fromB" not in fields,
                }
            )
        return result
    finally:
        s.close()


with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp).resolve()
    a = root / "Assets"
    a.mkdir()
    (root / "Packages").mkdir()
    shader = a / "Root.shader"
    src = 'Shader "S2" {\nSubShader {\n'
    for n in "AB":
        src += (
            'Pass {\nName "'
            + n
            + '"\nHLSLPROGRAM\n#pragma vertex Vert\n#define USE_'
            + n
            + ' 1\n#include "Shared.hlsl"\nENDHLSL\n}\n'
        )
    src += "}\n}"
    shader.write_text(src)
    header = a / "Shared.hlsl"
    text = """#if defined(USE_A)
struct Data { float fromA; float baseField; };
#else
struct Data { float fromB; float baseField; };
#endif
float Vert(Data input) { return input.baseField; }
"""
    header.write_text(text)
    data = {e: probe(e, root, shader, src, header, text) for e in ["s1", "guard"]}
    print(json.dumps(data, indent=2))

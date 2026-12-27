"""Do changes in one HLSL buffer affect a second, unrelated buffer?"""

import json
import os
import sys

from shader_s0 import ALPHA, CASES, PROJECTS, Client, position

engine = sys.argv[1]
root = PROJECTS / "MMD4Unity"
folder = (root / CASES["MMD4Unity"][0]).parent
docs = [
    {"uri": (folder / name).as_uri()} for name in ("MmdCommon.hlsl", "MmdInput.hlsl")
]
text = """struct V {
    float4 position : SV_Position;
#if defined(_ALPHATEST_ON)
    float2 uv : TEXCOORD0;
#endif
};
float4 probe(V input) : SV_Target {
#if defined(_ALPHATEST_ON)
    float2 bad = input.s0Missing;
#endif
    return input.position;
}
"""
client = Client(engine, root, docs[0]["uri"])
try:
    client.call(
        "initialize",
        processId=os.getpid(),
        rootUri=root.as_uri(),
        capabilities={
            "workspace": {"configuration": True},
            "textDocument": {"diagnostic": {}},
        },
    )
    client.send(method="initialized", params={})
    for doc in docs:
        client.send(
            method="textDocument/didOpen",
            params={
                "textDocument": {
                    **doc,
                    "version": 1,
                    "languageId": "hlsl",
                    "text": text,
                }
            },
        )
    client.settle(0.6)
    for index, enabled in [(0, False), (0, True), (1, False), (1, True), (0, False)]:
        macros = {ALPHA: 1} if enabled else {}
        if client.sense:
            client.send(
                method="textDocument/didChangeShaderVariant",
                params={
                    "shaderVariant": {
                        **docs[index],
                        "shadingLanguage": "Hlsl",
                        "entryPoint": "probe",
                        "stage": "fragment",
                        "includes": [],
                        "defines": {k: str(v) for k, v in macros.items()},
                    }
                },
            )
        else:
            client.call(
                "workspace/executeCommand",
                command="shaderlab.setAnalysisVariant",
                arguments=[
                    {
                        "mode": "editor",
                        "definedMacros": macros,
                        "undefinedMacros": [] if enabled else [ALPHA],
                    }
                ],
            )
        client.settle(0.35)
        results = []
        for doc in docs:
            result = client.call(
                "textDocument/completion",
                textDocument=doc,
                position=position(text, text.index("input.position") + 6),
                context={"triggerKind": 2, "triggerCharacter": "."},
            )
            labels = sorted(
                i["label"]
                for i in (result["items"] if isinstance(result, dict) else result)
            )
            errors = None
            if client.sense:
                diagnostics = client.call("textDocument/diagnostic", textDocument=doc)[
                    "items"
                ]
                errors = any("s0Missing" in d["message"] for d in diagnostics)
            results.append({"completion": labels, "missing_error": errors})
        print(
            json.dumps(
                {
                    "engine": engine,
                    "document": index,
                    "alpha": enabled,
                    "results": results,
                }
            ),
            flush=True,
        )
    client.call("shutdown")
    client.send(method="exit", params=None)
    client.p.stdin.close()
finally:
    if client.p.poll() is None:
        client.p.terminate()
        client.p.wait(timeout=5)

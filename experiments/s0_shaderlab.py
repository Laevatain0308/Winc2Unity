"""Native ShaderLab entry point and include resolution probes for ownself."""

import json
import os

from shader_s0 import CASES, PROJECTS, Client, position

for name, (include, _, entry, _, _) in CASES.items():
    root = PROJECTS / name
    mmd = name == "MMD4Unity"
    path = (
        (root / include).with_name("MmdClassic.shader")
        if mmd
        else root / "Assets/Scripts/Rendering/Shader/Lit/Lit.shader"
    )
    text = path.read_text()
    uri = path.as_uri()
    client = Client("own", root, uri)
    try:
        client.call(
            "initialize",
            processId=os.getpid(),
            rootUri=root.as_uri(),
            capabilities={},
            initializationOptions={
                "includes": {"projectRoot": str(root)},
                "unity": {"analysisProfile": "d3d11"},
            },
        )
        client.send(method="initialized", params={})
        client.send(
            method="textDocument/didOpen",
            params={
                "textDocument": {
                    "uri": uri,
                    "languageId": "shaderlab",
                    "version": 1,
                    "text": text,
                }
            },
        )
        client.call("textDocument/documentSymbol", textDocument={"uri": uri})
        client.settle(1)
        for token in (
            [entry, "MmdCommon.hlsl", "MmdClassicVertex"]
            if mmd
            else [entry, "DepthOnlyPass.hlsl", "CommonDepthOnlyKeywords.hlsl"]
        ):
            offset = text.index(
                token,
                text.index("#pragma vertex " + entry) if token.endswith(".hlsl") else 0,
            )
            result = client.call(
                "textDocument/definition",
                textDocument={"uri": uri},
                position=position(text, offset + 2),
            )
            print(
                json.dumps({"project": name, "token": token, "result": result}).replace(
                    root.as_uri(), "<root>"
                ),
                flush=True,
            )
        client.call("shutdown")
        client.send(method="exit", params=None)
        client.p.stdin.close()
        client.p.wait(timeout=4)
    finally:
        if client.p.poll() is None:
            client.p.kill()
            client.p.wait()

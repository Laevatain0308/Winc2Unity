"""Run the Endfield Hair regression against Unity DXC with in-memory edits only."""

from verify_shader_s1 import PROJECTS, LspClient, pos_of


def main():
    root = PROJECTS / "MMD4Unity"
    path = root / "Assets/MMDLocal/EndField/Shaders/Character/Endfield_Hair.shader"
    source = path.read_text()
    uri = path.as_uri()
    client = LspClient(root)

    def command(name, **args):
        return client.call(
            "workspace/executeCommand",
            {"command": "winc.shader." + name, "arguments": [dict(uri=uri, **args)]},
        )

    def diagnostics(method, **params):
        before = client.diag_events.get(uri, 0)
        client.send(method=method, params=params)
        return client.wait_for_diag(uri, before)

    def edit(version, text):
        return diagnostics(
            "textDocument/didChange",
            textDocument={"uri": uri, "version": version},
            contentChanges=[{"text": text}],
        )

    try:
        client.call(
            "initialize",
            {
                "rootUri": root.as_uri(),
                "capabilities": {
                    "experimental": {"documentContext": True, "contextLine": True}
                },
            },
        )
        client.send(method="initialized", params={})
        assert command("status")["dxcAvailable"]
        result = diagnostics(
            "textDocument/didOpen",
            textDocument={
                "uri": uri,
                "version": 1,
                "languageId": "shaderlab",
                "text": source,
            },
        )
        assert not result, result
        names = [
            "ForwardLit",
            "ForwardOutline",
            "HairBangsReveal",
            "ShadowCaster",
            "DepthOnly",
            "DepthNormals",
        ]
        contexts = command("listContexts")["contexts"]
        assert [ctx["passName"] for ctx in contexts] == names, contexts
        for ctx in contexts[1:] + contexts[:1]:
            line = source[:source.index("HLSLPROGRAM", source.index('Name "' + ctx["passName"] + '"'))].count("\n") + 1
            result = diagnostics(
                "winc/contextLine", textDocument={"uri": uri}, version=1, line=line
            )
            assert not result, (ctx["passName"], result)
            assert command("listContexts")["activeContextId"] == ctx["id"]
        for flags in [["_ALPHATEST_ON", "_STROKE_ON", "_USE_TOON_RAMP"], []]:
            before = client.diag_events[uri]
            command("setVariant", clear=True, enable=flags)
            result = client.wait_for_diag(uri, before)
            assert not result, result
        for version, needle in [(2, "HLSLINCLUDE"), (3, "HLSLPROGRAM")]:
            typo = "s4MissingType"
            broken = "\n" + source.replace(needle, needle + "\n" + typo + " test;", 1)
            result = edit(version, broken)
            assert any(
                d["severity"] == 1
                and typo in d["message"]
                and d["range"]["start"] == pos_of(broken, typo)
                for d in result
            ), result
        assert not edit(4, source)
        print(
            "Endfield Hair: six passes, variant round trip, shared/program errors and recovery passed"
        )
    finally:
        client.close()


if __name__ == "__main__":
    main()

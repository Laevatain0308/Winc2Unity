"""Stage and unsaved host isolation on the actual Hair/Outline pair."""
from experiments.s2 import run as bench


def main():
    root = bench.s1.PROJECTS / "MMD4Unity"
    folder = root / "Assets/MMDLocal/EndField/Shaders"
    host = folder / "Character/Endfield_Hair.shader"
    head = folder / "ShaderLibrary/Passes/EndfieldOutlinePass.hlsl"
    s = bench.Session("s1", root)
    uri = host.as_uri()

    def check(action, expected=None):
        n = s.c.diag_events.get(uri, 0)
        action()
        errors = s.c.wait_for_diag(uri, n)
        if not expected:
            assert not errors, errors[:3]
        else:
            assert len(errors) == 1 and expected in errors[0]["message"], errors[:3]

    try:
        source = host.read_text()
        test = source.replace("#pragma vertex LitPassVertex", """#pragma vertex LitPassVertex
#if defined(_SCREEN_SPACE_OCCLUSION)
  #if defined(SHADER_STAGE_VERTEX)
    LeakedStage bad;
  #elif defined(SHADER_STAGE_FRAGMENT)
    ExpectedStage bad;
  #endif
#endif""", 1)
        check(lambda: s.open(host, test))
        check(lambda: s.set(host, ["_SCREEN_SPACE_OCCLUSION"], []), "ExpectedStage")
        check(lambda: s.set(host, [], []))
        check(lambda: s.open(host, source))
        uri = head.as_uri()
        check(lambda: s.open(head, head.read_text()))
        check(lambda: s.command("setContext", uri=uri, contextId="Endfield_Hair.shader:ForwardOutline:1"))
        name = "ENDFIELD_HAIR_OUTLINE_OPAQUE"
        assert name in source
        marker = "float hairAlphaMask"
        code = head.read_text()
        offset = code.index(marker)
        line = code[:offset].count("\n")
        check(lambda: s.open(head, code.replace(marker, "BadType hairAlphaMask")), "BadType")
        check(lambda: s.open(host, source.replace(name, "DISABLED_FOR_TEST")))
        # A removed definition may still come from a package. Explicit undef is decisive.
        check(lambda: s.open(host, source.replace("#define " + name + " 1", "#undef " + name)))
        info = s.command("listContexts", uri=uri)
        assert any(r["start"]["line"] <= line <= r["end"]["line"] for r in info["inactiveRegions"])
        check(lambda: s.open(host, source), "BadType")
        check(lambda: s.open(head, code))
        print("fragment variant isolation, live host changes, diagnostic recovery passed")
    finally:
        s.close()


if __name__ == "__main__":
    main()

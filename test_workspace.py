import json
from pathlib import Path
import tempfile
import unittest
import xml.etree.ElementTree as ET

from configure import configure
from workspace import projects, solution


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cache = Path(tmp.name) / "cache"
        self.root = Path(tmp.name).resolve() / "案例 & Unity"
        self.root.mkdir()
        self.config = self.root / "config.json"
        self.sln = self.root / (self.root.name + ".sln")
        self.slnx = self.root / (self.root.name + ".slnx")
        self.cs = self.root / "Assembly-CSharp.csproj"
        self.cs.touch()

    def test_prefers_sln_without_player(self):
        self.slnx.write_text('<Solution><Project Path="Missing.csproj"/></Solution>')
        self.sln.write_text('\ufeffProject("a") = "C#", "Assembly-CSharp.csproj", "x"\r\n'
                            'Project("a") = "Player", "Assembly-CSharp.Player.csproj", "y"')
        self.assertEqual(projects(self.root), [self.cs])

    def test_xml_and_cache(self):
        self.slnx.write_text('<Solution><Project Path="Assembly-CSharp.csproj"/></Solution>')
        target = solution(self.root, self.cache)
        self.assertEqual(ET.parse(target).find("Project").get("Path"), str(self.cs))
        before = target.stat().st_mtime_ns
        self.assertEqual(solution(self.root, self.cache).stat().st_mtime_ns, before)
        self.assertFalse(target.is_relative_to(self.root))

    def test_rejects_missing_and_external(self):
        (self.root.parent / "External.csproj").touch()
        for rel in ["Missing.csproj", "../External.csproj", "Only.Player.csproj"]:
            self.slnx.write_text(f'<Solution><Project Path="{rel}"/></Solution>')
            with self.assertRaises(ValueError):
                projects(self.root)

    def test_preserves_user_settings(self):
        before = {"editor":{"size":16},"lsp":{"enabled":True,"commands":{"rust":"other"}}}
        self.config.write_text(json.dumps(before))
        for remove in [False, False, True, True]:
            configure(self.config, remove)
        self.assertEqual(json.loads(self.config.read_text()), before)

    def test_never_replaces_provider(self):
        original = '{"lsp":{"commands":{"csharp":"other"}}}'
        self.config.write_text(original)
        for remove in (True, False):
            with self.assertRaises(SystemExit):
                configure(self.config, remove)
        self.assertEqual(self.config.read_text(), original)

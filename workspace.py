"""Build an editor-only solution outside the Unity project before starting Roslyn."""
import hashlib
import os
from pathlib import Path
import re
import tempfile
import xml.etree.ElementTree as ET

BASE = Path(__file__).resolve().parent


def projects(root):
    sln = root / (root.name + ".sln")
    slnx = root / (root.name + ".slnx")
    if sln.is_file():
        paths = re.findall(r'^Project\("[^"]+"\)\s*=\s*"[^"]+",\s*"([^"]+\.csproj)"',
                           sln.read_text(encoding="utf-8-sig"), re.M | re.I)
    elif slnx.is_file():
        paths = [node.attrib["Path"] for node in ET.parse(slnx).iter("Project")]
    else:
        raise ValueError(f"Generate project files in {root} with Unity first")
    result = set()
    for rel in paths:
        if not rel.lower().endswith(".csproj") or rel.lower().endswith(".player.csproj"):
            continue
        project = (root / rel.replace("\\", "/")).resolve()
        if not project.is_relative_to(root) or not project.is_file():
            raise ValueError(f"Missing or external project {project}. Check Unity project generation.")
        result.add(project)
    if not result:
        raise ValueError(f"No editor projects found in {root}")
    return sorted(result)


def solution(root, cache):
    directory = cache / hashlib.sha256(os.fsencode(root)).hexdigest()[:20]
    doc = ET.Element("Solution")
    for project in projects(root):
        ET.SubElement(doc, "Project", Path=str(project))
    ET.indent(doc)
    content = ET.tostring(doc, encoding="utf-8")
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / "Editor.slnx"
    if not target.exists() or target.read_bytes() != content:
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as tmp:
            tmp.write(content)
        os.replace(tmp.name, target)
    return target


def main():
    root = Path.cwd()
    server = BASE / ".tools/csharp-ls"
    if not server.is_file():
        raise SystemExit(f"Install csharp-ls 0.28.0 in {server.parent}")
    args = [str(server)]
    if (root / "ProjectSettings/ProjectVersion.txt").is_file() and (root / "Assets").is_dir():
        try:
            args.extend(["--solution", str(solution(root, BASE / ".local/solutions"))])
        except (ValueError, OSError, ET.ParseError) as error:
            raise SystemExit(str(error))
    os.execv(server, args)


if __name__ == "__main__":
    main()

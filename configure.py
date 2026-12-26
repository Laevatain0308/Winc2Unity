"""Register the local launcher without replacing an existing C# provider."""
import argparse
import json
from pathlib import Path
import os
import tempfile

def configure(path, remove=False):
    command = {"command": str(Path(__file__).resolve().with_name("winc-unity-lsp"))}
    original = path.read_bytes()
    config = json.loads(original)
    lsp = config.setdefault("lsp", {})
    commands = lsp.setdefault("commands", {})
    if any(k.lower() == "csharp" and (k != "csharp" or v != command) for k,v in commands.items()):
        raise SystemExit("Existing C# provider left unchanged")
    if remove:
        if "csharp" not in commands:
            return
        del commands["csharp"]
        if not commands:
            del lsp["commands"]
    else:
        if lsp.get("enabled") is False:
            raise SystemExit("Enable LSP in Winc before installing")
        if "csharp" in commands:
            return
        commands["csharp"] = command
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        tmp.write((json.dumps(config, ensure_ascii=False, indent=2) + "\n").encode())
    try:
        os.chmod(tmp.name, path.stat().st_mode & 0o777)
        if original != path.read_bytes():
            raise SystemExit("Winc settings changed during update")
        os.replace(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--remove", action="store_true")
    configure(Path.home() / "Library/Application Support/winc/config.json", parser.parse_args().remove)

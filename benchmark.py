"""Exercise real MMD4Unity code through stdio, with edits confined to server memory."""
import itertools
import json
from pathlib import Path
import signal
import statistics
import subprocess
import sys
import time

LAUNCHER = Path(__file__).resolve().with_name("winc-unity-lsp")


def send(stream, **fields):
    raw = json.dumps(dict(jsonrpc="2.0", **fields)).encode()
    stream.write(f"Content-Length: {len(raw)}\r\n\r\n".encode() + raw)
    stream.flush()


def read(stream):
    headers = {}
    while True:
        line = stream.readline()
        if not line:
            raise EOFError("csharp-ls exited")
        if not line.strip():
            break
        key, value = line.split(b":", 1)
        headers[key.lower()] = value.strip()
    return json.loads(stream.read(int(headers[b"content-length"])))


def run(proc, root, start):
    seq = itertools.count(1)
    samples = {}
    def notify(method, **params):
        send(proc.stdin, method=method, params=params)

    def call(method, **params):
        i = next(seq)
        then = time.monotonic()
        send(proc.stdin, method=method, id=i, params=params)
        while True:
            response = read(proc.stdout)
            if "method" in response:
                if "id" in response:
                    items = response.get("params", {}).get("items", [])
                    value = [{} for _ in items] if response["method"] == "workspace/configuration" else None
                    send(proc.stdin, id=response["id"], result=value)
            elif response.get("id") == i:
                if "error" in response:
                    raise RuntimeError(response["error"])
                samples.setdefault(method, []).append(round((time.monotonic()-then)*1000, 2))
                return response["result"]

    path = root / "Assets/MMD/Runtime/Animation/MmdSampler.cs"
    doc = dict(uri=path.as_uri())
    source = path.read_text(encoding="utf-8-sig")
    lines = source.splitlines()
    def pos(needle, offset):
        line = next(i for i,s in enumerate(lines) if needle in s)
        return dict(line=line, character=lines[line].index(needle)+offset)

    member = pos("Mathf.Clamp01", 6)
    curve = pos("Ease(Curve", 6)
    call("initialize", rootUri=root.as_uri(), processId=None,
         workspaceFolders=[dict(uri=root.as_uri(), name=root.name)],
         capabilities=dict(workspace=dict(configuration=True,workspaceFolders=True),
                           textDocument=dict(hover=dict(contentFormat=["markdown"]),completion={},diagnostic={})))
    notify("initialized")
    notify("textDocument/didOpen", textDocument=dict(**doc, languageId="csharp", version=1, text=source))
    for iteration in range(11):
        hover = call("textDocument/hover", textDocument=doc, position=pos("Mathf.Clamp01",9))
        assert "Clamps value" in str(hover), hover
        if iteration == 0:
            print("First correct hover (s)", round(time.monotonic()-start,3))
        result = call("textDocument/completion", textDocument=doc, position=member)
        entries = result if isinstance(result,list) else result["items"]
        assert {"Clamp","Clamp01"} <= {item["label"] for item in entries}
        target = call("textDocument/definition", textDocument=doc, position=curve)
        assert "VmdAsset.cs" in str(target), target
        refs = call("textDocument/references", textDocument=doc, position=curve, context={"includeDeclaration":False})
        assert len(refs) == 6 and any("MmdReader.cs" in ref["uri"] for ref in refs), refs
    print("Candidates",len(entries),"definition",target,"references",len(refs))
    version = 1
    previous = None
    for iteration in range(12):
        version += 1
        bad = iteration % 2 == 0
        point = pos("Mathf.Clamp01", 9)
        end = dict(point, character=point["character"]+int(bad))
        notify("textDocument/didChange",textDocument=dict(**doc,version=version),
               contentChanges=[dict(range=dict(start=point,end=end),text="" if bad else "m")])
        report = call("textDocument/diagnostic",textDocument=doc,**({"previousResultId":previous} if previous else {}))
        previous = report.get("resultId")
        assert report["kind"] == "full" and ("CS0117" in str(report)) == bad, report
    print("method, first_ms, warm_median_ms, warm_max_ms, warm_count")
    for method, timings in samples.items():
        if len(timings)>1:
            print(method,timings[0],round(statistics.median(timings[1:]),2),max(timings[1:]),len(timings)-1)
    call("shutdown")
    notify("exit")
    proc.wait(timeout=10)


if __name__ == "__main__":
    root = Path(sys.argv[1]).resolve()
    signal.signal(signal.SIGALRM, lambda *_: sys.exit("LSP benchmark timed out"))
    signal.alarm(150)
    start = time.monotonic()
    with subprocess.Popen([LAUNCHER], cwd=root, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
        try:
            run(proc, root, start)
        finally:
            if proc.poll() is None:
                proc.kill()
